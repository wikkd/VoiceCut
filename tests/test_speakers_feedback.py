"""声纹反馈单元测试：locked 防覆盖 + 样本吸收 + 静默重匹配（monkeypatch 嵌入避免模型）。"""
from __future__ import annotations

import numpy as np
import pytest

from app import speakers

# ── 静默更新的「附近」排除区（样本 ±10s 内的片段不改绑） ──────

def test_sample_zones_and_nearby_detection() -> None:
    from app.web import projects as pb
    samples = [
        {"item_id": "it1", "seg_id": "s1", "character_id": "cA", "start": 10.0, "end": 14.0},
        {"item_id": "it2", "seg_id": "s2", "character_id": "cA", "start": 0.0, "end": 2.0},
    ]
    zones = pb._sample_zones(samples, "it1")          # 只取同一素材的样本
    assert zones == [(0.0, 24.0)]
    assert pb._seg_in_zones(12.0, 16.0, zones) is True    # 与样本区重叠
    assert pb._seg_in_zones(9.0, 11.0, zones) is True     # 紧邻样本
    assert pb._seg_in_zones(33.0, 36.0, zones) is False   # 10s 之外不动心
    assert pb._seg_in_zones(0.0, 5.0, pb._sample_zones(samples, "it2")) is True
    assert pb._seg_in_zones(0.0, 5.0, []) is False
    # 空/坏样本不炸
    assert pb._sample_zones([], "it1") == []
    assert pb._sample_zones([{"item_id": "it1"}], "it1") == []

# ── locked：bind_segments 不重绑、不拆分 ──────────────────────

def test_bind_segments_respects_locked() -> None:
    spk = [{"start": 0.0, "end": 4.0, "label": "说话人1"}]
    char_of = {"说话人1": "char_A"}
    locked_seg = {"id": "s1", "start": 0.0, "end": 4.0, "text": "手改",
                  "characterId": "char_manual", "locked": True}
    normal_seg = {"id": "s2", "start": 0.0, "end": 4.0, "text": "自动"}
    out, mixed = speakers.bind_segments([locked_seg, normal_seg], spk, char_of)
    assert mixed == 0
    by_id = {s["id"]: s for s in out}
    assert by_id["s1"]["characterId"] == "char_manual"   # 锁定段角色不被覆盖
    assert by_id["s1"]["text"] == "手改"
    assert by_id["s2"]["characterId"] == "char_A"        # 普通段正常绑定


def test_bind_segments_locked_mixed_not_split() -> None:
    # 锁定段即使被判 mixed 也不拆分、不解绑
    spk = [{"start": 0.0, "end": 1.0, "label": "A"},
           {"start": 1.0, "end": 2.0, "label": "B"}]
    seg = {"id": "s1", "start": 0.0, "end": 2.0, "text": "人工成果",
           "characterId": "char_X", "locked": True}
    out, mixed = speakers.bind_segments([seg], spk, {}, new_id=lambda p: f"{p}_n")
    assert len(out) == 1 and out[0]["characterId"] == "char_X"
    assert mixed == 0   # 未计入待拆分


# ── locked：normalize_segments 不删除/不吞噬 ──────────────────

def test_normalize_segments_protects_locked() -> None:
    dup_a = {"id": "a", "start": 1.0, "end": 5.0, "text": "长", "locked": True}
    dup_b = {"id": "b", "start": 1.0, "end": 4.0, "text": "短"}   # 与 a 同起点、被包含
    out, removed = speakers.normalize_segments([dup_a, dup_b])
    assert removed == 0                          # 锁定段不被删，也不吞噬 b
    assert {s["id"] for s in out} == {"a", "b"}
    # 对照：无锁定时照常去重
    out2, removed2 = speakers.normalize_segments(
        [{**dup_a, "locked": False}, dup_b])
    assert removed2 == 1 and {s["id"] for s in out2} == {"a"}


# ── absorb_character_sample：质心运行平均 ─────────────────────

def test_absorb_character_sample() -> None:
    base = np.array([1.0, 0.0, 0.0], dtype=np.float32)
    chars = [{"id": "c1", "embedding": speakers.embedding_to_b64(base), "emb_count": 1}]
    sample = np.array([0.0, 1.0, 0.0])
    out = speakers.absorb_character_sample(chars, "c1", sample)
    emb = speakers.embedding_from_b64(out[0]["embedding"])
    expected = (base + sample) / 2
    np.testing.assert_allclose(emb, expected, atol=1e-6)
    assert out[0]["emb_count"] == 2
    # 角色不存在 / 样本无效 → 原样返回
    assert speakers.absorb_character_sample(chars, "nope", sample) == chars
    assert speakers.absorb_character_sample(chars, "c1", None) == chars


# ── rescan_assignments：静默重匹配规则 ────────────────────────

@pytest.fixture()
def fake_embed(monkeypatch, tmp_path):
    """按片段中点返回两簇嵌入：中点<5 → 簇A[1,0]，否则簇B[0,1]。"""
    def _pick():
        return _fake
    def _fake(mono, sr, start, end):
        return np.array([1.0, 0.0]) if (start + end) / 2 < 5 else np.array([0.0, 1.0])
    monkeypatch.setattr(speakers, "_pick_embed_fn", _pick)
    monkeypatch.setattr(speakers, "read_mono16k",
                        lambda p: (np.zeros(16000, dtype=np.float32), 16000))
    wav = tmp_path / "x.wav"
    wav.write_bytes(b"RIFF")   # 只需存在（read_mono16k 已被 mock）
    return _fake, str(wav)


def test_rescan_binds_unassigned_and_skips_locked(fake_embed) -> None:
    _, wav = fake_embed
    chars = [{"id": "cA", "embedding": speakers.embedding_to_b64(np.array([1.0, 0.0])), "emb_count": 3},
             {"id": "cB", "embedding": speakers.embedding_to_b64(np.array([0.0, 1.0])), "emb_count": 3}]
    segs = [
        {"id": "u1", "start": 2.0, "end": 3.0, "characterId": None},            # → cA
        {"id": "lk", "start": 2.5, "end": 3.5, "characterId": None, "locked": True},  # 跳过
        {"id": "mx", "start": 3.0, "end": 4.0, "characterId": None, "mixed": True},   # 跳过
        {"id": "u2", "start": 8.0, "end": 9.0, "characterId": None},            # → cB
    ]
    sources = [{"item_id": "it1", "wav_path": wav, "segments": segs}]
    changes, stats = speakers.rescan_assignments(sources, chars)
    assert changes == {("it1", "u1"): "cA", ("it1", "u2"): "cB"}
    assert stats["bound"] == 2 and stats["skipped"] == 2


def test_rescan_moves_only_with_margin(fake_embed) -> None:
    _, wav = fake_embed
    chars = [{"id": "cA", "embedding": speakers.embedding_to_b64(np.array([1.0, 0.0])), "emb_count": 5},
             {"id": "cB", "embedding": speakers.embedding_to_b64(np.array([0.0, 1.0])), "emb_count": 5}]
    # 段中点 7（簇B），当前绑 cA → 应以明显差距改绑 cB
    segs = [{"id": "m1", "start": 6.0, "end": 8.0, "characterId": "cA"},
            {"id": "m2", "start": 6.0, "end": 8.0, "characterId": "cB"}]  # 已正确 → 不动
    sources = [{"item_id": "it1", "wav_path": wav, "segments": segs}]
    changes, stats = speakers.rescan_assignments(sources, chars)
    assert changes == {("it1", "m1"): "cB"}
    assert stats["moved"] == 1 and stats["bound"] == 0


# ── 端到端：worker 写回阶段跳过样本附近的片段 ─────────────────

def _mkctx(tmp_path):
    from app.config import AppConfig
    from app.media_store import MediaStore
    from app.tasks import TaskManager
    from app.web import projects as projects_bp
    from app.web.context import WebContext
    cfg = AppConfig(workdir=tmp_path)
    tm = TaskManager(gpu_workers=1, cpu_workers=1)
    return cfg, WebContext(cfg, MediaStore(cfg.workdir), tm, None), projects_bp


def test_feedback_worker_skips_segments_near_samples(tmp_path, monkeypatch) -> None:
    """静默重匹配写回时，与样本区（±10s）相交的片段不改绑——用户可能还在改。

    素材 it1 含样本段 s1(10-14) 与两段未指派段：n1(12-16) 落在排除区内、
    f1(60-64) 在区外。若无排除，两段都会被绑到 cA；有排除时只有 f1 改绑。
    """
    from app import db
    from app import project as pr
    from app.media_store import MediaItem
    cfg, c, projects_bp = _mkctx(tmp_path)
    pid = db.ensure_default_project(db.get_conn(cfg.workdir))
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"RIFF")                       # 只需存在（read_mono16k 已 mock）
    c.store.add(MediaItem(id="it1", name="a", wav_path=wav, duration=120.0,
                          sample_rate=16000, project_id=pid))
    pr.save_project(cfg.workdir, "it1", {"segments": [
        {"id": "s1", "start": 10.0, "end": 14.0, "text": "样本", "characterId": "cA"},
        {"id": "n1", "start": 12.0, "end": 16.0, "text": "附近", "characterId": None},
        {"id": "f1", "start": 60.0, "end": 64.0, "text": "远处", "characterId": None}]})
    pr.save_pool(cfg.workdir, pid, [
        {"id": "cA", "embedding": speakers.embedding_to_b64(np.array([1.0, 0.0])),
         "emb_count": 3}])

    def fake_pick():                               # 一律返回 cA 方向的嵌入
        return lambda mono, sr, a, b: np.array([1.0, 0.0])
    monkeypatch.setattr(speakers, "_pick_embed_fn", fake_pick)
    monkeypatch.setattr(speakers, "read_mono16k",
                        lambda p: (np.zeros(16000, dtype=np.float32), 16000))

    samples = [{"item_id": "it1", "seg_id": "s1", "character_id": "cA",
                "start": 10.0, "end": 14.0}]
    out = projects_bp._speakers_feedback_worker(c, pid, samples)

    segs = {s["id"]: s for s in pr.load_project(cfg.workdir, "it1")["segments"]}
    assert out["skipped_nearby"] == 1
    assert segs["n1"]["characterId"] is None       # 附近段：不动（等用户改完再说）
    assert segs["f1"]["characterId"] == "cA"       # 远段：照常绑定
    assert segs["s1"]["characterId"] == "cA"       # 样本段自身不受影响
    assert out["bound"] == 1 and out["moved"] == 0  # 报实际写回数，不是 rescan 层的 2


# ── 识别写回保名合并：任务快照不得盖回任务期间的改名 ──────────

def test_merge_pool_fields_preserves_rename(tmp_path) -> None:
    """识别 worker 收尾经 _merge_pool_fields 写回：任务期间的用户改名/配色以
    最新池为准；speakerLabels/embedding 等任务字段正常并入；任务新建的角色
    追加；drop_ids（孤儿/stale 清理）仍生效。这是「角色池无法改名」的根修。"""
    from app import db
    from app import project as pr
    from app.config import AppConfig
    from app.media_store import MediaStore
    from app.tasks import TaskManager
    from app.web import projects as projects_bp
    from app.web.context import WebContext
    cfg = AppConfig(workdir=tmp_path)
    c = WebContext(cfg, MediaStore(cfg.workdir),
                   TaskManager(gpu_workers=1, cpu_workers=1), None)
    pid = db.ensure_default_project(db.get_conn(cfg.workdir))
    pr.save_pool(cfg.workdir, pid, [
        {"id": "c1", "name": "初名", "color": "#111111",
         "embedding": speakers.embedding_to_b64(np.array([1.0, 0.0])), "emb_count": 1}])

    # 任务开始时的快照（名字还是初名）；任务运行期间用户改名 + 池里出现一个待清理孤儿
    task_chars = [
        {"id": "c1", "name": "初名", "color": "#111111", "speakerLabels": ["p1:说话人1"],
         "embedding": speakers.embedding_to_b64(np.array([0.0, 1.0])), "emb_count": 2},
        {"id": "c2", "name": "说话人2", "color": "#222222", "speakerLabels": ["p1:说话人2"]},
    ]
    pr.save_pool(cfg.workdir, pid, [
        {"id": "c1", "name": "用户名", "color": "#ff0000",
         "embedding": speakers.embedding_to_b64(np.array([1.0, 0.0])), "emb_count": 1},
        {"id": "cX", "name": "待清理孤儿", "color": "#333333"}])

    out = projects_bp._merge_pool_fields(
        c, pid, task_chars, fields=("speakerLabels", "embedding", "emb_count"),
        append_new=True, drop_ids={"cX"})
    by_id = {ch["id"]: ch for ch in out}
    assert by_id["c1"]["name"] == "用户名"                  # 改名不被任务快照盖回
    assert by_id["c1"]["color"] == "#ff0000"                # 配色同理
    assert by_id["c1"]["speakerLabels"] == ["p1:说话人1"]   # 任务字段并入
    np.testing.assert_allclose(
        speakers.embedding_from_b64(by_id["c1"]["embedding"]), [0.0, 1.0], atol=1e-6)
    assert by_id["c2"]["name"] == "说话人2"                 # 任务新建角色追加
    assert "cX" not in by_id                                # 孤儿清理仍生效
    disk = {ch["id"]: ch for ch in pr.load_pool(cfg.workdir, pid)["characters"]}
    assert disk["c1"]["name"] == "用户名" and "c2" in disk and "cX" not in disk


# ── 打包进化：吸收 / 重匹配拆分 ──────────────────────────────

def _mk_pool_ctx(tmp_path):
    from app import db
    from app.config import AppConfig
    from app.media_store import MediaItem, MediaStore
    from app.tasks import TaskManager
    from app.web import projects as projects_bp
    from app.web.context import WebContext
    cfg = AppConfig(workdir=tmp_path)
    c = WebContext(cfg, MediaStore(cfg.workdir),
                   TaskManager(gpu_workers=1, cpu_workers=1), None)
    pid = db.ensure_default_project(db.get_conn(cfg.workdir))
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"RIFF")                       # 只需存在（read_mono16k 已 mock）
    c.store.add(MediaItem(id="it1", name="a", wav_path=wav, duration=120.0,
                          sample_rate=16000, project_id=pid))
    return cfg, c, projects_bp, pid


def test_absorb_worker_updates_centroid_without_rescan(tmp_path, monkeypatch) -> None:
    """absorb 只并质心：emb_count 增长，片段指派零改动（重匹配由 rescan 单独做）。

    这是「打包进化」的验收半边：连续多批吸收不触发任何全量比对。"""
    from app import project as pr
    cfg, c, projects_bp, pid = _mk_pool_ctx(tmp_path)
    pr.save_project(cfg.workdir, "it1", {"segments": [
        {"id": "s1", "start": 10.0, "end": 14.0, "text": "样本", "characterId": "cA"},
        {"id": "s2", "start": 60.0, "end": 64.0, "text": "远处", "characterId": None}]})
    pr.save_pool(cfg.workdir, pid, [
        {"id": "cA", "name": "角色A",
         "embedding": speakers.embedding_to_b64(np.array([1.0, 0.0])), "emb_count": 3}])
    monkeypatch.setattr(speakers, "_ecapa_embedding_cpu",
                        lambda mono, sr, a, b: np.array([1.0, 0.0]))
    monkeypatch.setattr(speakers, "read_mono16k",
                        lambda p: (np.zeros(16000, dtype=np.float32), 16000))
    samples = [{"item_id": "it1", "seg_id": "s1", "character_id": "cA",
                "start": 10.0, "end": 14.0}]
    out = projects_bp._speakers_absorb_worker(c, pid, samples)
    assert out["absorbed"] == 1
    chars = {ch["id"]: ch for ch in pr.load_pool(cfg.workdir, pid)["characters"]}
    assert chars["cA"]["emb_count"] == 4           # 质心吸收 +1
    segs = {s["id"]: s for s in pr.load_project(cfg.workdir, "it1")["segments"]}
    assert segs["s2"]["characterId"] is None       # 无重匹配：远处段不动


def test_rescan_worker_binds_and_respects_zones(tmp_path, monkeypatch) -> None:
    """rescan-only：用池内当前质心做一次全量比对 + 写回；±10s 排除区仍生效；
    质心本身零改动（不吸收）。这是「打包进化」的另一半：全量比对只跑一次。"""
    from app import project as pr
    cfg, c, projects_bp, pid = _mk_pool_ctx(tmp_path)
    pr.save_project(cfg.workdir, "it1", {"segments": [
        {"id": "s1", "start": 10.0, "end": 14.0, "text": "样本", "characterId": "cA"},
        {"id": "n1", "start": 12.0, "end": 16.0, "text": "附近", "characterId": None},
        {"id": "f1", "start": 60.0, "end": 64.0, "text": "远处", "characterId": None}]})
    pr.save_pool(cfg.workdir, pid, [
        {"id": "cA", "name": "角色A",
         "embedding": speakers.embedding_to_b64(np.array([1.0, 0.0])), "emb_count": 3}])
    monkeypatch.setattr(speakers, "_pick_embed_fn",
                        lambda: (lambda mono, sr, a, b: np.array([1.0, 0.0])))
    monkeypatch.setattr(speakers, "read_mono16k",
                        lambda p: (np.zeros(16000, dtype=np.float32), 16000))
    samples = [{"item_id": "it1", "seg_id": "s1", "character_id": "cA",
                "start": 10.0, "end": 14.0}]
    out = projects_bp._speakers_rescan_worker(c, pid, samples)
    assert out["absorbed"] == 0                    # 不吸收
    assert out["skipped_nearby"] == 1 and out["bound"] == 1
    segs = {s["id"]: s for s in pr.load_project(cfg.workdir, "it1")["segments"]}
    assert segs["n1"]["characterId"] is None       # 附近段：不动
    assert segs["f1"]["characterId"] == "cA"       # 远段：绑定
    chars = {ch["id"]: ch for ch in pr.load_pool(cfg.workdir, pid)["characters"]}
    assert chars["cA"]["emb_count"] == 3           # 质心零改动
