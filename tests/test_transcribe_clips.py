"""transcribe_clips_full: single-pass word->clip mapping tests."""
from __future__ import annotations

from pathlib import Path

import pytest

from app import transcribe
from app.tasks import TaskCancelled


class _FakeWord:
    # 对齐 faster-whisper Word dataclass：文本字段是 .word（无 .text）
    def __init__(self, start: float, end: float, word: str) -> None:
        self.start = start
        self.end = end
        self.word = word


class _FakeSeg:
    def __init__(self, start: float, end: float, words: list) -> None:
        self.start = start
        self.end = end
        self.words = words


class _FakeInfo:
    duration = 10.0


class _FakeModel:
    def transcribe(self, path, **kw):
        assert kw.get("word_timestamps") is True
        segs = [
            _FakeSeg(0.0, 2.0, [
                _FakeWord(0.0, 0.5, "a"),
                _FakeWord(1.0, 1.5, "b"),
                _FakeWord(1.6, 1.9, "c"),
            ]),
            _FakeSeg(4.0, 6.0, [
                _FakeWord(4.1, 4.4, "d"),
                _FakeWord(5.2, 5.5, "e"),
            ]),
        ]
        return iter(segs), _FakeInfo()


def _patch(monkeypatch) -> None:
    monkeypatch.setattr(transcribe, "_load_model", lambda m, t: _FakeModel())
    monkeypatch.setattr(transcribe, "_init_runtime", lambda: None)


def test_clip_word_mapping(monkeypatch, tmp_path: Path) -> None:
    _patch(monkeypatch)
    wav = tmp_path / "x.wav"
    wav.write_bytes(b"x")
    clips = [(0.0, 1.2), (1.2, 2.0), (3.0, 5.3), (8.0, 9.0)]
    texts = transcribe.transcribe_clips_full(wav, clips, language="ja", model="medium")
    # midpoints: a=0.25, b=1.25, c=1.75, d=4.25, e=5.35
    assert texts == ["a", "bc", "d", ""]


def test_single_pass_single_model_load(monkeypatch, tmp_path: Path) -> None:
    calls = {"n": 0}
    monkeypatch.setattr(transcribe, "_load_model",
                        lambda m, t: (calls.__setitem__("n", calls["n"] + 1) or _FakeModel()))
    monkeypatch.setattr(transcribe, "_init_runtime", lambda: None)
    wav = tmp_path / "x.wav"
    wav.write_bytes(b"x")
    transcribe.transcribe_clips_full(wav, [(0, 2), (2, 4), (4, 6)], language="ja")
    assert calls["n"] == 1


def test_cancelled_raises(monkeypatch, tmp_path: Path) -> None:
    _patch(monkeypatch)
    wav = tmp_path / "x.wav"
    wav.write_bytes(b"x")
    with pytest.raises(TaskCancelled):
        transcribe.transcribe_clips_full(wav, [(0, 1)], cancelled_cb=lambda: True)


# ── _map_words_to_clips（二分实现）──────────────────────────
def test_map_boundaries_and_degenerate() -> None:
    words = [(2.0, 3.0, "う"), (0.9, 1.1, "あ"), (1.9, 2.1, "い")]  # mids 2.5, 1.0, 2.0
    # 中点 == clip 起点 → 归入；== 终点 → 不归入（与旧扫描一致）
    assert transcribe._map_words_to_clips(words, [(1.0, 2.0), (2.0, 3.0), (5.0, 6.0)]) \
        == ["あ", "いう", ""]
    assert transcribe._map_words_to_clips([], [(0, 10)]) == [""]
    assert transcribe._map_words_to_clips([(0, 1, "x")], []) == []
    # 坏 clip（起点大于终点）→ 空，不抛异常
    assert transcribe._map_words_to_clips([(0.0, 1.0, "x")], [(5.0, 3.0)]) == [""]


def test_map_equivalent_to_naive_scan() -> None:
    import random

    rng = random.Random(42)
    t, words = 0.0, []
    for _ in range(300):
        dur = rng.uniform(0.1, 0.8)
        words.append((t, t + dur, f"w{len(words)}"))
        t += dur + rng.uniform(0.0, 0.3)
    clips = []
    for _ in range(80):
        cs = rng.uniform(0, t)
        clips.append((cs, cs + rng.uniform(0.2, 2.0)))

    def naive():
        out = []
        for cs, ce in clips:
            out.append("".join(w for ws, we, w in words if cs <= (ws + we) / 2.0 < ce))
        return out

    assert transcribe._map_words_to_clips(words, clips) == naive()