"""llm_fix 的单元测试：停顿检测、LLM 输出守护、提案结构（不联网）。"""
from __future__ import annotations

import json

import numpy as np

from app.llm_fix import build_proposals, find_pauses, pause_segments


def _tone_with_gaps(sr: int = 16000) -> np.ndarray:
    """1s 语音 + 0.4s 静音 + 1s 语音 + 0.4s 静音 + 1s 语音。"""
    t = np.arange(sr, dtype=np.float32) / sr
    tone = (np.sin(2 * np.pi * 440 * t) * 0.8).astype(np.float32)
    silence = np.zeros(int(0.4 * sr), dtype=np.float32)
    return np.concatenate([tone, silence, tone, silence, tone])


def test_find_pauses_hits_both_gaps() -> None:
    sr = 16000
    mono = _tone_with_gaps(sr)
    cuts = find_pauses(mono, sr)
    assert len(cuts) == 2
    # 第一处 ≈1.0~1.4s 区间中点，第二处 ≈2.4~2.8s
    assert 0.95 < cuts[0] < 1.45
    assert 2.35 < cuts[1] < 2.85


def test_find_pauses_no_gap_no_cut() -> None:
    sr = 16000
    t = np.arange(sr * 2, dtype=np.float32) / sr
    mono = (np.sin(2 * np.pi * 440 * t) * 0.8).astype(np.float32)
    assert find_pauses(mono, sr) == []


def test_pause_segments_bounds() -> None:
    segs = pause_segments([np.zeros(16000 * 3, dtype=np.float32)], 16000, [1.0, 2.0])
    assert len(segs) == 3
    assert abs(segs[0] - 1.0) < 0.05 and abs(segs[2] - 1.0) < 0.05


def test_llm_split_guards_invalid_output(monkeypatch) -> None:
    """LLM 输出越界 seg / 空文本 / 幻觉纠错必须被守护过滤。"""
    import app.llm_fix as m
    settings = {"llm": {"api_key": "k", "model": "m", "base_url": "http://x"}}

    class FakeResp:
        def __enter__(self): return self
        def __exit__(self, *a): pass

        def read(self):
            inner = json.dumps({
                "lines": [
                    {"text": "第一句。", "seg": 0},
                    {"text": "", "seg": 1},
                    {"text": "越界句。", "seg": 9},
                    {"text": "  ", "seg": 1},
                ],
                "corrections": [
                    {"from": "無名", "to": "有名", "conf": "high"},
                    {"from": "同じ", "to": "同じ", "conf": "high"},
                    {"from": "", "to": "何か", "conf": "high"},
                    {"from": "x", "to": "y", "conf": "狂野"},
                ],
                "name_errors": [
                    {"from": "クーベー", "to": "キュゥべえ", "conf": "high"},
                    {"from": "キュゥべえ", "to": "キュゥべえ", "conf": "high"},
                ],
            })
            return json.dumps({
                "choices": [{"message": {"content": inner}}],
            }).encode()


    monkeypatch.setattr(m.urllib.request, "urlopen", lambda *a, **k: FakeResp())
    out = m.llm_split(settings, "第一句。第二句。", [2.0, 2.0], "", "", 4.0)
    assert len(out["lines"]) == 1
    assert out["lines"][0]["text"] == "第一句。"
    assert out["needs_recut"] is False
    assert len(out["corrections"]) == 2
    assert out["corrections"][0] == {"from": "無名", "to": "有名", "conf": "high"}
    assert out["corrections"][1]["conf"] == "low"
    assert out["name_errors"] == [{"from": "クーベー", "to": "キュゥべえ", "conf": "high"}]


def test_build_proposals_shape() -> None:
    p = build_proposals("wd", "item1", "seg1", 10.0, 18.0, "素材A",
                        "粘连文本", {"lines": [{"text": "句1。", "seg": 0}],
                                     "needs_recut": False}, [3.2])
    assert p["status"] == "pending"
    assert p["new_lines"][0]["text"] == "句1。"
    assert p["cuts"] == [3.2]
