"""清晰度打分单元测试：合成信号验证分项与排序，导出过滤/排序。"""
from __future__ import annotations

import numpy as np
import soundfile as sf

from app import dataset as dataset_mod
from app import voice_quality as vq_mod

SR = 16000


def _write(path, x: np.ndarray, sr: int = SR) -> str:
    sf.write(str(path), x.astype(np.float32), sr)
    return str(path)


def _tone(seconds: float, freq: float = 220.0, amp: float = 0.3, sr: int = SR) -> np.ndarray:
    t = np.arange(int(seconds * sr)) / sr
    return (np.sin(2 * np.pi * freq * t) * amp).astype(np.float32)


def test_score_clean_above_noisy(tmp_path) -> None:
    """纯净谐波 + 适度停顿 > 白噪声打底的信号。"""
    clean = _tone(2.0)
    clean[int(0.8 * SR):int(1.2 * SR)] = 0.0            # 短停顿
    rng = np.random.default_rng(7)
    noisy = (_tone(2.0) * 0.4 + rng.normal(0, 0.25, int(2.0 * SR))).astype(np.float32)
    a = vq_mod.score_clip_data(clean, SR)["q"]
    b = vq_mod.score_clip_data(noisy, SR)["q"]
    assert 0.0 <= a <= 100.0 and 0.0 <= b <= 100.0
    assert a > b + 10


def test_score_clipping_penalized(tmp_path) -> None:
    good = _tone(2.0, amp=0.3)
    clipped = np.clip(_tone(2.0, amp=3.0), -0.95, 0.95)  # 大幅削波
    a = vq_mod.score_clip_data(good, SR)["q"]
    b = vq_mod.score_clip_data(clipped, SR)["q"]
    assert a > b


def test_score_silence_penalized() -> None:
    mostly_silent = np.zeros(int(2.0 * SR), dtype=np.float32)
    mostly_silent[int(1.8 * SR):] = _tone(0.2, amp=0.3)
    full = _tone(2.0, amp=0.3)
    a = vq_mod.score_clip_data(full, SR)["q"]
    b = vq_mod.score_clip_data(mostly_silent, SR)["q"]
    assert a > b + 15


def test_score_short_clip_zero() -> None:
    r = vq_mod.score_clip_data(np.zeros(int(0.01 * SR), dtype=np.float32), SR)
    assert r["q"] == 0.0


def test_score_band_labels() -> None:
    assert vq_mod.score_band(85) == "优"
    assert vq_mod.score_band(70) == "良"
    assert vq_mod.score_band(30) == "差"
    assert vq_mod.score_band(None) == ""


def test_export_min_score_filter_and_sort(tmp_path) -> None:
    """min_score 过滤低分 + list.txt 按分数降序（高分在前 = 主要素材）。"""
    src = _write(tmp_path / "s.wav", np.concatenate([_tone(12.0)]))
    segs = [
        dataset_mod.DatasetSegment(item_id="it", start=0, end=3, text="低分", score=20),
        dataset_mod.DatasetSegment(item_id="it", start=3, end=6, text="高分", score=90),
        dataset_mod.DatasetSegment(item_id="it", start=6, end=9, text="中分", score=70),
        dataset_mod.DatasetSegment(item_id="it", start=9, end=12, text="低分2", score=10),
    ]
    out = tmp_path / "ds"
    res = dataset_mod.export_dataset(src, segs, out, min_score=50)
    # 低分（20/10）被跳过
    reasons = [s["reason"] for s in res["skipped"]]
    assert sum(1 for r in reasons if "清晰度过低" in r) == 2
    # list.txt 顺序：90 分在前，70 分在后
    lines = res["list_content"].strip().splitlines()
    assert len(lines) == 2
    assert lines[0].endswith("高分") and lines[1].endswith("中分")


def test_export_locked_bypasses_min_score(tmp_path) -> None:
    """人工锁定片段绕过 min_score：机器分数不再拦人工确认过的素材。

    场景：用户精选的第4集评分中位 85.6，min_score=85 若无豁免会砍掉一半
    精选成果（人工听过 = 比 q 分数更权威的质量判断）。
    """
    src = _write(tmp_path / "s.wav", np.concatenate([_tone(12.0)]))
    segs = [
        dataset_mod.DatasetSegment(item_id="it", start=0, end=3, text="锁低分", score=40, locked=True),
        dataset_mod.DatasetSegment(item_id="it", start=3, end=6, text="未锁低分", score=40),
        dataset_mod.DatasetSegment(item_id="it", start=6, end=9, text="未锁高分", score=90),
    ]
    out = tmp_path / "ds"
    res = dataset_mod.export_dataset(src, segs, out, min_score=85)
    kept = res["list_content"].strip().splitlines()
    # 锁定低分 + 未锁高分入选；未锁低分仍被拦
    assert len(kept) == 2
    assert any(kept_line.endswith("锁低分") for kept_line in kept)
    reasons = [s["reason"] for s in res["skipped"]]
    assert sum(1 for r in reasons if "清晰度过低" in r) == 1


def test_export_signature_includes_locked(tmp_path) -> None:
    """锁定状态变化必须改变导出指纹（决定哪些片段过 min_score 门槛）。"""
    from app.gptsovits import export_signature

    settings = {"root": str(tmp_path), "exp_root": "logs"}
    src = _write(tmp_path / "a.wav", _tone(3.0))
    segs = [dataset_mod.DatasetSegment(item_id="it", start=0, end=3,
                                       text="a", score=90, locked=False)]
    base = export_signature(settings, "e", segs, {"it": src})
    segs[0].locked = True
    flipped = export_signature(settings, "e", segs, {"it": src})
    assert base != flipped
    # 稳定性：同输入两次签名一致
    assert flipped == export_signature(settings, "e", segs, {"it": src})


def test_score_wav_windows_matches_whole_file(tmp_path) -> None:
    """流式逐窗口打分与「全量读入再切片」逐值一致（质检门流式化的等价性保证）。"""
    import pytest

    from app.audio_ops import read_wav
    from app.voice_quality import score_clip_data, score_wav_windows

    t = np.linspace(0, 2, 2 * SR, endpoint=False)
    rng = np.random.default_rng(7)
    x = (0.2 * np.sin(2 * np.pi * 300 * t)
         + 0.05 * rng.standard_normal(t.size)).astype(np.float32)
    path = tmp_path / "x.wav"
    sf.write(str(path), x, SR)
    wins = [(0.0, 0.5), (0.5, 1.4), (1.5, 2.0), (1.9, 2.5)]
    data, sr = read_wav(path)
    for (a, b), q in zip(wins, score_wav_windows(str(path), wins)):
        i0, i1 = max(0, int(a * sr)), min(data.shape[0], int(b * sr))
        expect = score_clip_data(data[i0:i1], sr)["q"] if i1 > i0 else 0.0
        assert q == pytest.approx(expect)
