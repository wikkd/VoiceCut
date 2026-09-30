"""闲置进化：质心重建 / 端到端升级流 / 跨空间守卫 / 守护线程 tick。"""
from __future__ import annotations

import time
import types

import numpy as np
import pytest

from app import db, idle_evolve, speakers
from app import project as pr
from app.config import AppConfig
from app.emb_cache import EmbStore
from app.media_store import MediaItem, MediaStore
from app.tasks import TaskManager
from app.web import projects as projects_bp
from app.web.context import WebContext

SR = 16000


class _GeoModel:
    """嵌入 = [窗口均值, 1, 0]：mono 各区间填不同常数即可精确控制余弦几何。"""

    def __init__(self) -> None:
        self.calls: list[int] = []

    def encode_batch(self, x):
        import torch

        self.calls.append(int(x.shape[0]))
        v = torch.stack([x.float().mean(dim=1),
                         torch.ones(x.shape[0]), torch.zeros(x.shape[0])], dim=1)
        return v.unsqueeze(1)


def _mono() -> np.ndarray:
    # 40s 静音底，各段区间填常数（+0.8=A 空间，-0.8/-0.7=B 空间）
    m = np.zeros(40 * SR, dtype=np.float32)
    for a, b, v in [(10, 12, 0.8), (14, 16, 0.8), (20, 22, -0.8),
                    (24, 26, -0.7), (30, 32, 0.8)]:
        m[a * SR:b * SR] = v
    return m


def _seg(sid: str, a: float, b: float, cid: str | None = None,
         locked: bool = False) -> dict:
    d = {"id": sid, "start": a, "end": b, "text": "x"}
    if cid:
        d["characterId"] = cid
    if locked:
        d["locked"] = True
    return d


@pytest.fixture()
def ctx(tmp_path, monkeypatch):
    monkeypatch.setattr(speakers, "read_mono16k",
                        lambda p: (_mono(), SR))
    cfg = AppConfig(workdir=tmp_path)
    c = WebContext(cfg, MediaStore(cfg.workdir),
                   TaskManager(gpu_workers=1, cpu_workers=1), None)
    pid = db.ensure_default_project(db.get_conn(cfg.workdir))
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"RIFF")
    c.store.add(MediaItem(id="it1", name="a", wav_path=wav, duration=40.0,
                          sample_rate=SR, project_id=pid))
    return cfg, c, pid


@pytest.fixture(autouse=True)
def _reset_watcher():
    with idle_evolve._state_lock:
        idle_evolve._state.update({"tid": None, "pid": None})
    idle_evolve._backoff.clear()
    yield
    with idle_evolve._state_lock:
        idle_evolve._state.update({"tid": None, "pid": None})
    idle_evolve._backoff.clear()


def _pool(c, pid: str, chars: list) -> None:
    pr.save_pool(c.cfg.workdir, pid, chars)


# ── 源解析 / 强源构建 ─────────────────────────────────────────
def test_strong_target_respects_pin(monkeypatch) -> None:
    monkeypatch.delenv("VC_SPEAKER_MODEL", raising=False)
    assert speakers.strong_target() == speakers.STRONG_MODEL
    monkeypatch.setenv("VC_SPEAKER_MODEL", "org/pinned")
    assert speakers.strong_target() == "org/pinned"


def test_build_strong_shortcuts_when_global_matches(monkeypatch) -> None:
    sentinel = object()
    monkeypatch.setattr(speakers, "_EMBEDDER", sentinel)
    monkeypatch.setattr(speakers, "_EMBEDDER_SRC", speakers.STRONG_MODEL)
    monkeypatch.setattr(speakers, "_build_encoder",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("called")))
    model, src = speakers.build_strong_embedder()
    assert model is sentinel and src == speakers.STRONG_MODEL


def test_private_embed_fn_registered_and_batched(monkeypatch) -> None:
    monkeypatch.setattr(speakers, "_ECAPA_BATCH_IMPLS",
                        dict(speakers._ECAPA_BATCH_IMPLS))  # 快照，测试后随 monkeypatch 还原
    m = _GeoModel()
    fn = speakers.make_private_embed_fn(m)
    assert fn in speakers._ECAPA_BATCH_IMPLS
    out = speakers.embed_ranges(fn, _mono(), SR, [(10.0, 12.0), (20.0, 22.0)])
    assert len(m.calls) == 1 and m.calls[0] == 2          # 一次批量前向
    assert abs(out[0][0] - 0.8) < 1e-3 and abs(out[1][0] + 0.8) < 1e-3


def test_resolve_tag_freezes(monkeypatch) -> None:
    monkeypatch.setattr(speakers, "_frozen_src", "")
    monkeypatch.setattr(speakers, "_EMBEDDER_SRC", "")
    monkeypatch.setattr(speakers, "_EMBEDDER_CPU", None)
    monkeypatch.setattr(speakers, "_model_cached",
                        lambda d: d.endswith("ecapa-voxceleb"))
    t1 = speakers.resolve_embedder_tag()
    assert t1.endswith("ecapa-voxceleb")
    assert speakers._frozen_src == t1                     # 冻结：后续调用一致
    assert speakers.resolve_embedder_tag() == t1


# ── 质心重建 ─────────────────────────────────────────────────
def test_rebuild_centroids_means_and_cache(ctx, monkeypatch) -> None:
    monkeypatch.setattr(speakers, "_ECAPA_BATCH_IMPLS",
                        dict(speakers._ECAPA_BATCH_IMPLS))
    cfg, c, pid = ctx
    pr.save_project(cfg.workdir, "it1", {"segments": [
        _seg("s1", 10, 12, "cA"), _seg("s2", 14, 16, "cA"),
        _seg("s3", 20, 22, "cB"), _seg("s5", 30, 32, None)]})
    _pool(c, pid, [{"id": "cA", "name": "A"}, {"id": "cB", "name": "B"}])
    m = _GeoModel()
    store = EmbStore(cfg.workdir, "fake/strong")
    fn = speakers.make_private_embed_fn(m)
    sources = [{"item_id": "it1", "wav_path": c.store.get("it1").wav_path,
                "segments": pr.load_project(cfg.workdir, "it1")["segments"]}]
    out = projects_bp._rebuild_centroids(c, pr.load_pool(cfg.workdir, pid)["characters"],
                                         sources, store, fn)
    by_id = {ch["id"]: ch for ch in out}
    assert abs(speakers.embedding_from_b64(by_id["cA"]["embedding"])[0] - 0.8) < 1e-3
    assert by_id["cA"]["emb_count"] == 2
    assert by_id["cB"]["emb_count"] == 1                  # 未指派段不算入任何角色
    assert store.load("it1", store.sig(str(cfg.workdir / "a.wav")),
                      [(10.0, 12.0)])                     # 缓存已落 fake/strong 键


# ── 端到端：升级 + 精修 + 收养 + 记 tag ──────────────────────
def test_idle_worker_full_flow(ctx, monkeypatch) -> None:
    monkeypatch.setattr(speakers, "_ECAPA_BATCH_IMPLS",
                        dict(speakers._ECAPA_BATCH_IMPLS))
    cfg, c, pid = ctx
    pr.save_project(cfg.workdir, "it1", {"segments": [
        _seg("s1", 10, 12, "cA"), _seg("s2", 14, 16, "cA"),
        _seg("s3", 20, 22, "cB"), _seg("s4", 24, 26, "cB", locked=True),
        _seg("s5", 30, 32, None)]})
    _pool(c, pid, [{"id": "cA", "name": "A"}, {"id": "cB", "name": "B"}])
    m = _GeoModel()
    adopted: list = []
    monkeypatch.setattr(speakers, "strong_target", lambda: "fake/strong")
    monkeypatch.setattr(speakers, "build_strong_embedder", lambda: (m, "fake/strong"))
    monkeypatch.setattr(speakers, "adopt_embedder",
                        lambda model, src: adopted.append((model, src)))
    out = projects_bp._idle_evolve_worker(c, pid)
    assert out["ok"] is True and out["model"] == "fake/strong"
    assert adopted and adopted[0][1] == "fake/strong"
    assert pr.get_pool_emb_model(cfg.workdir, pid) == "fake/strong"
    segs = {s["id"]: s for s in pr.load_project(cfg.workdir, "it1")["segments"]}
    assert segs["s5"]["characterId"] == "cA"              # 未分配段被新空间绑定
    assert segs["s4"].get("locked") and segs["s4"]["characterId"] == "cB"
    chars = {ch["id"]: ch for ch in pr.load_pool(cfg.workdir, pid)["characters"]}
    assert abs(speakers.embedding_from_b64(chars["cA"]["embedding"])[0] - 0.8) < 1e-3


def test_idle_worker_model_failure_no_tag(ctx, monkeypatch) -> None:
    cfg, c, pid = ctx
    _pool(c, pid, [{"id": "cA", "name": "A"}])
    monkeypatch.setattr(speakers, "strong_target", lambda: "fake/strong")
    monkeypatch.setattr(speakers, "build_strong_embedder",
                        lambda: (_ for _ in ()).throw(RuntimeError("offline")))
    out = projects_bp._idle_evolve_worker(c, pid)
    assert out["ok"] is False and "offline" in out["error"]
    assert pr.get_pool_emb_model(cfg.workdir, pid) == ""  # 失败不记 tag


# ── 跨空间守卫 ───────────────────────────────────────────────
def test_guards_skip_on_space_mismatch(ctx, monkeypatch) -> None:
    cfg, c, pid = ctx
    _pool(c, pid, [{"id": "cA", "name": "A", "embedding": None, "emb_count": 0}])
    pr.set_pool_emb_model(cfg.workdir, pid, "old/model")
    monkeypatch.setattr(speakers, "resolve_embedder_tag", lambda: "new/model")
    ab = projects_bp._speakers_absorb_worker(c, pid, [])
    assert ab.get("skipped_voiceprint")
    rs = projects_bp._speakers_rescan_worker(c, pid, [], use_cpu_embed=True)
    assert rs.get("skipped_voiceprint") and rs["moved"] == 0


# ── 守护线程 tick ────────────────────────────────────────────
class _StubTasks:
    def __init__(self) -> None:
        self.submitted: list = []
        self.cancelled: list = []
        self.status = "running"

    def active(self) -> list:
        return []

    def submit(self, fn, *a, **kw) -> str:
        self.submitted.append((fn, a, kw))
        return "t1"

    def get(self, tid: str) -> dict:
        return {"status": self.status}

    def cancel(self, tid: str) -> bool:
        self.cancelled.append(tid)
        return True


def _tick_ctx(tmp_path, tasks):
    cfg = AppConfig(workdir=tmp_path)
    return WebContext(cfg, MediaStore(cfg.workdir), tasks, None)


def test_tick_submit_once_then_cancel_on_activity(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("VC_IDLE_EVOLVE_MIN", "20")
    stub = _StubTasks()
    c = _tick_ctx(tmp_path, stub)
    monkeypatch.setattr(idle_evolve, "_input_idle_seconds", lambda: 10.0)
    monkeypatch.setattr(idle_evolve, "_next_project", lambda c: "p1")
    idle_evolve._tick(c)
    assert stub.submitted == []                           # 有人在用 → 不开工
    monkeypatch.setattr(idle_evolve, "_input_idle_seconds", lambda: 1300.0)
    idle_evolve._tick(c)
    assert len(stub.submitted) == 1
    assert stub.submitted[0][2]["kind"] == "idle_evolve"
    assert stub.submitted[0][2]["gpu_small"] is True
    idle_evolve._tick(c)
    assert len(stub.submitted) == 1                       # 运行中不重复提交
    monkeypatch.setattr(idle_evolve, "_input_idle_seconds", lambda: 5.0)
    idle_evolve._tick(c)
    assert stub.cancelled == ["t1"]                       # 用户回来了 → 撤


def test_tick_error_backoff(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("VC_IDLE_EVOLVE_MIN", "20")
    stub = _StubTasks()
    stub.status = "error"
    cfg = AppConfig(workdir=tmp_path)
    pid = db.ensure_default_project(db.get_conn(cfg.workdir))
    c = WebContext(cfg, MediaStore(cfg.workdir), stub, None)
    monkeypatch.setattr(idle_evolve, "_input_idle_seconds", lambda: 1300.0)
    with idle_evolve._state_lock:
        idle_evolve._state.update({"tid": "t1", "pid": pid})
    idle_evolve._tick(c)
    assert idle_evolve._backoff[pid] > time.time()        # 失败冷却
    idle_evolve._backoff[pid] = time.time() + 3600.0
    idle_evolve._tick(c)
    assert stub.submitted == []                           # 退避中的项目不再被选


def test_threshold_env_off(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("VC_IDLE_EVOLVE_MIN", "0")
    assert idle_evolve.threshold_seconds() == 0.0
    stub = _StubTasks()
    c = _tick_ctx(tmp_path, stub)
    monkeypatch.setattr(idle_evolve, "_input_idle_seconds", lambda: 99999.0)
    monkeypatch.setattr(idle_evolve, "_next_project", lambda c: "p1")
    idle_evolve._tick(c)
    assert stub.submitted == []                           # 关闭 → 永不开工


def test_next_project_skips_tagged_and_backoff(tmp_path) -> None:
    cfg = AppConfig(workdir=tmp_path)
    conn = db.get_conn(cfg.workdir)
    p1 = db.ensure_default_project(conn)
    idle_evolve._backoff.clear()
    c = types.SimpleNamespace(cfg=cfg)
    assert idle_evolve._next_project(c) == p1             # 未升级 → 待办
    pr.set_pool_emb_model(cfg.workdir, p1, speakers.strong_target())
    assert idle_evolve._next_project(c) is None           # 已升级 → 跳过
    pr.set_pool_emb_model(cfg.workdir, p1, "old/model")
    idle_evolve._backoff[p1] = time.time() + 3600.0
    assert idle_evolve._next_project(c) is None           # 退避中 → 跳过
