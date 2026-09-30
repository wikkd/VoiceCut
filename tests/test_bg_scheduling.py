"""小任务走 CPU 池 + 后台线程限核降优先级的回归。

锁死四件事：
1. VC_BG_AFFINITY 解析：auto 留前台 1/3 逻辑核、区间/列表/off/非法输入；
2. 限核初始化在 Windows 上真实调用不抛错（纯调度优化，失败静默）；
3. 声纹缓存暖检查：无 tag/无行 → 冷（回落 GPU），有行 → 暖（小任务走 CPU 池）；
4. rescan_assignments 尊重显式传入的 emb_fn（CPU 池路径用 CPU 声纹实例），
   embed_ranges 按注册表对 CPU 实例同样启用批量。
"""
from __future__ import annotations

import numpy as np

from app import db, speakers
from app.emb_cache import EmbStore
from app.tasks import _parse_bg_cores, _tune_background_thread

# ── VC_BG_AFFINITY 解析 ──────────────────────────────────────


def test_parse_bg_cores_auto_leaves_foreground_third() -> None:
    auto = _parse_bg_cores("auto", 12)
    assert auto == sum(1 << i for i in range(4, 12))   # 逻辑 0-3 留给前台
    assert _parse_bg_cores("auto", 6) == sum(1 << i for i in range(2, 6))


def test_parse_bg_cores_explicit_and_off() -> None:
    n = 12
    assert _parse_bg_cores("off", n) is None
    assert _parse_bg_cores("OFF", n) is None
    assert _parse_bg_cores("none", n) is None
    assert _parse_bg_cores("4-11", n) == sum(1 << i for i in range(4, 12))
    assert _parse_bg_cores("0,3,7", n) == (1 << 0) | (1 << 3) | (1 << 7)
    assert _parse_bg_cores("4-99", n) == sum(1 << i for i in range(4, n))  # hi 越界收敛
    assert _parse_bg_cores("垃圾输入", n) is None            # 非法 → 不限核（安全兜底）


def test_tune_background_thread_smoke(monkeypatch) -> None:
    monkeypatch.setenv("VC_BG_AFFINITY", "auto")
    _tune_background_thread()   # win32 真调 API 也不应抛错；其他平台直接返回
    monkeypatch.setenv("VC_BG_AFFINITY", "off")
    _tune_background_thread()


# ── GPU 双车道：小任务副道与主池并行 ─────────────────────────


def test_gpu_small_lane_dispatch() -> None:
    """gpu_small 提交进 vc-gpu2 副道，与主 GPU 池（whisper/demucs）并行；
    gpu → 主池；默认 → CPU 池。"""
    import threading

    from app.tasks import TaskManager
    tm = TaskManager(gpu_workers=1, cpu_workers=1)
    names: dict[str, str] = {}
    evs = {k: threading.Event() for k in ("small", "big", "cpu")}

    def _mark(which: str) -> None:
        names[which] = threading.current_thread().name
        evs[which].set()

    tm.submit(_mark, "small", gpu_small=True)
    tm.submit(_mark, "big", gpu=True)
    tm.submit(_mark, "cpu")
    assert all(ev.wait(5) for ev in evs.values())
    assert names["small"].startswith("vc-gpu2")   # 副道
    assert names["big"].startswith("vc-gpu")      # 主道（whisper/demucs）
    assert names["cpu"].startswith("vc-cpu")


# ── 声纹缓存暖检查：决定反馈/补扫走 CPU 还是 GPU 池 ──────────


def _mkctx(tmp_path):
    from app.config import AppConfig
    from app.media_store import MediaStore
    from app.tasks import TaskManager
    from app.web import projects as projects_bp
    from app.web.context import WebContext
    cfg = AppConfig(workdir=tmp_path)
    c = WebContext(cfg, MediaStore(cfg.workdir),
                   TaskManager(gpu_workers=1, cpu_workers=1), None)
    return cfg, c, projects_bp


def test_emb_cache_warm_cold_and_warm(tmp_path, monkeypatch) -> None:
    from app.media_store import MediaItem

    cfg, c, projects_bp = _mkctx(tmp_path)
    pid = db.ensure_default_project(db.get_conn(cfg.workdir))
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"RIFF")
    c.store.add(MediaItem(id="it1", name="a", wav_path=wav, duration=120.0,
                          sample_rate=16000, project_id=pid))
    # resolve 现在加载前即可预测源（不再恒空）；项目无缓存行 → 冷（回落 GPU）
    monkeypatch.setattr(speakers, "_frozen_src", "")
    monkeypatch.setattr(speakers, "_EMBEDDER_SRC", "")
    monkeypatch.setattr(speakers, "_EMBEDDER_CPU", None)
    assert projects_bp._emb_cache_warm(c, pid) is False
    monkeypatch.setattr(speakers, "_frozen_src", "")
    monkeypatch.setattr(speakers, "_EMBEDDER_SRC", "test/src")
    store = EmbStore(tmp_path, speakers.resolve_embedder_tag())
    store.save("it1", (1, 2), [((0.0, 1.0), np.array([1.0], dtype=np.float32))])
    assert projects_bp._emb_cache_warm(c, pid) is True         # 有缓存行 → 暖


# ── rescan / embed_ranges 尊重显式 emb_fn（CPU 实例路径）─────


def test_rescan_prefers_explicit_emb_fn(tmp_path, monkeypatch) -> None:
    picked = {"n": 0}

    def _pick():
        picked["n"] += 1
        return lambda mono, sr, a, b: np.array([1.0, 0.0])

    monkeypatch.setattr(speakers, "_pick_embed_fn", _pick)
    monkeypatch.setattr(speakers, "read_mono16k",
                        lambda p: (np.zeros(1600, dtype=np.float32), 16000))
    wav = tmp_path / "x.wav"
    wav.write_bytes(b"RIFF")
    sources = [{"item_id": "it1", "wav_path": str(wav),
                "segments": [{"id": "s1", "start": 0.0, "end": 2.0, "characterId": None}]}]
    chars = [{"id": "cA", "embedding": speakers.embedding_to_b64(np.array([1.0, 0.0])),
              "emb_count": 1}]
    used = []

    def custom(mono, sr, a, b):
        used.append((a, b))
        return np.array([1.0, 0.0])

    changes, _st = speakers.rescan_assignments(sources, chars, emb_fn=custom)
    assert picked["n"] == 0                       # 显式传入的 emb_fn 优先，不回调 _pick
    assert used == [(0.0, 2.0)]
    assert changes == {("it1", "s1"): "cA"}


class _StubModel:
    """按行独立计算的假 ECAPA（与 test_embed_batching 同款），记录每次前向的批量大小。"""

    def __init__(self) -> None:
        self.calls: list[int] = []

    def encode_batch(self, x):
        import torch

        b = int(x.shape[0])
        self.calls.append(b)
        x = x.float()
        return torch.stack([x.mean(dim=1), x.std(dim=1), x.amax(dim=1)], dim=1)


def test_embed_ranges_batches_cpu_impl(tmp_path, monkeypatch) -> None:
    """CPU 声纹实例同样在注册表内 → 批量路径用 _load_embedder_cpu 的模型。"""
    stub = _StubModel()
    monkeypatch.setattr(speakers, "_load_embedder_cpu", lambda: stub)
    sr = 16000

    def t(sec):
        return (np.sin(2 * np.pi * 220 * np.arange(int(sr * sec)) / sr)
                * 0.3).astype(np.float32)

    mono = np.concatenate([t(1.0), np.zeros(sr, dtype=np.float32), t(1.0)])
    out = speakers.embed_ranges(speakers._ecapa_embedding_cpu, mono, sr,
                                [(0.0, 1.0), (2.0, 3.0)])
    assert stub.calls == [2]          # 两段等长窗落进同一批量
    assert all(e is not None for e in out)
