"""段级声纹持久缓存（app/emb_cache.py）的回归。

锁死三件事：
1. EmbStore 往返一致；素材指纹 / 模型变化自动失效；保存时清理同素材旧指纹行；
2. rescan_assignments 接缓存后判定与不接完全一致，且稳态（无新段）零前向、
   段重切只重算新区间；
3. 反馈 worker 端到端：同一批样本的第二轮反馈不再触发任何嵌入计算——
   这是「进化追上人工修正」的验收标准。

缓存路径要求 emb_fn 与 _ECAPA_EMBED_IMPL 同体（只有真实 ECAPA 才入缓存），
测试用可数的替身同时顶替两者；read_mono16k / embed_ranges 分别打桩，
避免真实解码与真实模型。
"""
from __future__ import annotations

import numpy as np
import pytest

from app import db, speakers
from app.emb_cache import EmbStore

# ── EmbStore：往返 / 失效 / 清理 ──────────────────────────────


def test_emb_store_roundtrip(tmp_path) -> None:
    store = EmbStore(tmp_path, "m1")
    sig = (111, 222)
    store.save("it1", sig, [((1.0, 3.5), np.array([1.0, 2.0], dtype=np.float32)),
                            ((10.0, 12.0), np.array([0.0, 1.0], dtype=np.float32))])
    hits = store.load("it1", sig, [(1.0, 3.5), (10.0, 12.0), (99.0, 100.0)])
    assert set(hits) == {(1.0, 3.5), (10.0, 12.0)}
    assert np.allclose(hits[(1.0, 3.5)], [1.0, 2.0])
    assert np.allclose(hits[(10.0, 12.0)], [0.0, 1.0])


def test_emb_store_invalidated_by_sig_and_model(tmp_path) -> None:
    store = EmbStore(tmp_path, "m1")
    store.save("it1", (111, 222), [((1.0, 2.0), np.array([1.0], dtype=np.float32))])
    assert (1.0, 2.0) in store.load("it1", (111, 222), [(1.0, 2.0)])
    assert store.load("it1", (333, 222), [(1.0, 2.0)]) == {}   # mtime 变 → 失效
    assert store.load("it1", None, [(1.0, 2.0)]) == {}         # 文件不可 stat → 不命中
    # 换模型 → 失效（ERES2Net 与 ECAPA 的向量空间不同，绝不混用）
    assert EmbStore(tmp_path, "m2").load("it1", (111, 222), [(1.0, 2.0)]) == {}
    # 保存新指纹后：同素材同模型的旧指纹行被一次性清理
    store.save("it1", (333, 222), [((5.0, 6.0), np.array([2.0], dtype=np.float32))])
    with db.lock():
        rows = store.conn.execute(
            "SELECT sig_mtime FROM seg_embeddings WHERE item_id='it1' AND model='m1'"
        ).fetchall()
    assert {r["sig_mtime"] for r in rows} == {333}


def test_emb_store_sig(tmp_path) -> None:
    assert EmbStore.sig(tmp_path / "nope.wav") is None
    f = tmp_path / "a.wav"
    f.write_bytes(b"RIFF")
    s = EmbStore.sig(f)
    assert s is not None and len(s) == 2


# ── rescan_assignments × 缓存：判定等价 + 稳态零前向 ──────────


def _sources(wav) -> list:
    """wav 必须是真实存在的文件（rescan 有存在性检查；内容无关，read_mono16k 已打桩）。"""
    return [{"item_id": "it1", "wav_path": str(wav),
             "segments": [
                 {"id": "s1", "start": 0.0, "end": 4.0, "characterId": None},
                 {"id": "s2", "start": 10.0, "end": 14.0, "characterId": None},
                 {"id": "s3", "start": 20.0, "end": 24.0, "characterId": "cA"},
             ]}]


def _chars():
    return [{"id": "cA", "embedding": speakers.embedding_to_b64(np.array([1.0, 0.0])),
             "emb_count": 3}]


@pytest.fixture()
def fake_ecapa(monkeypatch):
    """可数替身：同时顶替 _pick_embed_fn 与 _ECAPA_EMBED_IMPL（缓存门放行）。

    embed_ranges / read_mono16k 打桩：避免真实解码与真实模型，同时能数出
    「真正过 GPU 的区间数」。
    """
    calls = {"ranges": [], "direct": 0}

    def fake_fn(mono, sr, a, b):
        calls["direct"] += 1
        return np.array([1.0, 0.0])

    # 守卫现在是「emb_fn 是否在批量注册表内」：替身显式注册进去（loader 不会真被调）
    monkeypatch.setitem(speakers._ECAPA_BATCH_IMPLS, fake_fn, lambda: None)
    monkeypatch.setattr(speakers, "_pick_embed_fn", lambda: fake_fn)
    monkeypatch.setattr(speakers, "read_mono16k",
                        lambda p: (np.zeros(1600, dtype=np.float32), 16000))

    def counting_ranges(emb_fn, mono, sr, ranges):
        calls["ranges"].extend(ranges)
        return [np.array([1.0, 0.0]) for _ in ranges]

    monkeypatch.setattr(speakers, "embed_ranges", counting_ranges)
    return calls


def test_rescan_cache_equivalent_and_free_on_rerun(tmp_path, fake_ecapa) -> None:
    wav = tmp_path / "x.wav"
    wav.write_bytes(b"RIFF")
    store = EmbStore(tmp_path, speakers.embedder_tag())
    chars = _chars()
    ch1, st1 = speakers.rescan_assignments(_sources(wav), chars, emb_store=store)
    n1 = len(fake_ecapa["ranges"])
    assert n1 == 3                                   # 首轮：3 段全部计算
    ch2, st2 = speakers.rescan_assignments(_sources(wav), chars, emb_store=store)
    assert len(fake_ecapa["ranges"]) == n1           # 稳态：零新增前向
    assert ch1 == ch2 and st1 == st2                 # 判定与首轮完全一致
    # 段重切 → 只有新区间重算
    sources = _sources(wav)
    sources[0]["segments"][0]["end"] = 5.0
    speakers.rescan_assignments(sources, chars, emb_store=store)
    assert fake_ecapa["ranges"][n1:] == [(0.0, 5.0)]


def test_rescan_default_path_still_full_compute(tmp_path, fake_ecapa) -> None:
    """不传 emb_store → 历史行为不变：全量计算，纯函数不触库。"""
    wav = tmp_path / "x.wav"
    wav.write_bytes(b"RIFF")
    _ch, st = speakers.rescan_assignments(_sources(wav), _chars())
    assert len(fake_ecapa["ranges"]) == 3 and st["scanned"] == 3


def test_rescan_two_sources_with_prefetch(tmp_path, fake_ecapa) -> None:
    """多素材扫描走预解码流水线（内部 ThreadPoolExecutor）：结果与单素材一致。"""
    wav1 = tmp_path / "a.wav"
    wav1.write_bytes(b"RIFF")
    wav2 = tmp_path / "b.wav"
    wav2.write_bytes(b"RIFF")
    store = EmbStore(tmp_path, speakers.embedder_tag())
    s1 = _sources(wav1)[0]
    s2 = _sources(wav2)[0]
    s2["item_id"] = "it2"
    changes, stats = speakers.rescan_assignments([s1, s2], _chars(), emb_store=store)
    assert stats["scanned"] == 6
    assert {k[0] for k in changes} == {"it1", "it2"}   # 两个素材都完成比对+绑定


# ── 反馈 worker 端到端：第二轮零嵌入计算 ─────────────────────


def test_feedback_worker_second_run_free(tmp_path, monkeypatch) -> None:
    from app import project as pr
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
    wav.write_bytes(b"RIFF")            # 只需存在（read_mono16k 已打桩）
    c.store.add(MediaItem(id="it1", name="a", wav_path=wav, duration=120.0,
                          sample_rate=16000, project_id=pid))
    # n1 放在样本 ±10s 排除区之外，重匹配才允许改绑它
    pr.save_project(cfg.workdir, "it1", {"segments": [
        {"id": "s1", "start": 10.0, "end": 14.0, "text": "样本", "characterId": "cA"},
        {"id": "n1", "start": 60.0, "end": 64.0, "text": "远处", "characterId": None}]})
    pr.save_pool(cfg.workdir, pid, [
        {"id": "cA", "embedding": speakers.embedding_to_b64(np.array([1.0, 0.0])),
         "emb_count": 3}])

    calls = {"direct": 0, "ranges": []}

    def fake_fn(mono, sr, a, b):
        calls["direct"] += 1
        return np.array([1.0, 0.0])

    monkeypatch.setitem(speakers._ECAPA_BATCH_IMPLS, fake_fn, lambda: None)
    monkeypatch.setattr(speakers, "_pick_embed_fn", lambda: fake_fn)
    monkeypatch.setattr(speakers, "read_mono16k",
                        lambda p: (np.zeros(16000, dtype=np.float32), 16000))

    def counting_ranges(emb_fn, mono, sr, ranges):
        calls["ranges"].extend(ranges)
        return [np.array([1.0, 0.0]) for _ in ranges]

    monkeypatch.setattr(speakers, "embed_ranges", counting_ranges)

    samples = [{"item_id": "it1", "seg_id": "s1", "character_id": "cA",
                "start": 10.0, "end": 14.0}]
    out1 = projects_bp._speakers_feedback_worker(c, pid, samples)
    total1 = len(calls["ranges"]) + calls["direct"]
    assert total1 >= 2                  # 首轮：吸收 + 重匹配都要过 GPU
    out2 = projects_bp._speakers_feedback_worker(c, pid, samples)
    assert len(calls["ranges"]) + calls["direct"] == total1   # 第二轮：零嵌入计算
    assert out1["absorbed"] == 1 and out2["absorbed"] == 1
    segs = {s["id"]: s for s in pr.load_project(cfg.workdir, "it1")["segments"]}
    assert segs["n1"]["characterId"] == "cA"   # 重匹配结果已落盘
