"""训练链优化：评分缓存 / 降噪决策缓存 / epoch→进度映射（纯离线，不碰 GPU）。"""
from __future__ import annotations

from pathlib import Path

from app.asr_cache import AsrCache
from app.web import training


def _fake_vq(calls: list, scores_by_wav: dict):
    class _VQ:
        @staticmethod
        def score_wav_windows(wav_path, windows):
            calls.append((str(wav_path), tuple(windows)))
            return list(scores_by_wav[str(wav_path)])

    return _VQ()


def test_score_windows_cached_roundtrip(tmp_path: Path) -> None:
    cache = AsrCache(tmp_path)
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"x")
    windows = [(0.0, 1.0), (1.0, 2.0)]
    calls: list = []
    vq = _fake_vq(calls, {str(wav): [0.5, 7.25]})
    assert training._score_windows_cached(vq, cache, "it1", wav, windows) == [0.5, 7.25]
    assert len(calls) == 1                       # 首次真算
    assert training._score_windows_cached(vq, cache, "it1", wav, windows) == [0.5, 7.25]
    assert len(calls) == 1                       # 第二次命中缓存
    training._score_windows_cached(vq, cache, "it1", wav, [(0.0, 2.0)])
    assert len(calls) == 2                       # 窗口形状变化 → 键变化 → 重算


def test_denoise_decision_cached(tmp_path: Path) -> None:
    cache = AsrCache(tmp_path)
    wav = tmp_path / "v.wav"
    wav.write_bytes(b"x")
    assert not training._denoise_decision_cached(cache, "it1", wav)
    training._store_denoise_decision(cache, "it1", wav, -2.3)
    assert training._denoise_decision_cached(cache, "it1", wav)
    # wav 变了（指纹失效）→ 决策作废，允许重新尝试降噪
    wav.write_bytes(b"xy")
    assert not training._denoise_decision_cached(cache, "it1", wav)


def test_epoch_log_cb_maps_progress() -> None:
    updates: list = []

    class _Tasks:
        @staticmethod
        def update(task_id, **kw):
            updates.append(kw)

    class _C:
        tasks = _Tasks()

    lines: list = []
    cb = training._epoch_log_cb(lines.append, "tid1", _C(), "SoVITS(S2)", 16, 0.58, 0.72)
    cb("[12:41:45]   52%|  | 38/73 ...")     # 非 epoch 行只透传
    cb("INFO:鹿目圆:====> Epoch: 4")
    cb("INFO:鹿目圆:====> Epoch: 16")
    cb("INFO:鹿目圆:====> Epoch: 99")        # 超出 total 被夹住
    assert len(lines) == 4
    assert updates == [
        {"progress": 0.58 + 0.14 * 4 / 16, "message": "SoVITS(S2) 4/16 轮"},
        {"progress": 0.72, "message": "SoVITS(S2) 16/16 轮"},
        {"progress": 0.72, "message": "SoVITS(S2) 16/16 轮"},
    ]


def test_epoch_log_cb_without_total_is_passthrough() -> None:
    lines: list = []
    cb = training._epoch_log_cb(lines.append, None, None, "GPT(S1)", None, 0.0, 1.0)
    cb("INFO:鹿目圆:====> Epoch: 3")
    assert lines == ["INFO:鹿目圆:====> Epoch: 3"]
