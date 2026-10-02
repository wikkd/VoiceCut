"""ref 智能选择 + 响度归一（2026-10-02 感叹/长句 ref 匹配优化）。"""
from __future__ import annotations

from types import SimpleNamespace

from app import gptsovits, train_eval


def _seg(start, end, text, item_id="i1", score=None):
    return SimpleNamespace(start=start, end=end, text=text, item_id=item_id,
                           score=score)


SOURCES = {"i1": "/a.wav", "i2": "/b.wav", "i3": "/c.wav"}


def test_pick_ref_exclaim_matches_exclaim() -> None:
    """合成感叹句 → 优先选同层（感叹）ref，而不是时长更贴近 4s 的叙述段。
    注意 tier_of 的感叹层上限是 4s，ref 须 ≤4s 且 3~10s 合格 → 3~4s 感叹段。"""
    segs = [
        _seg(0, 4.0, "普通の叙述文です。", "i1", score=95),   # 4s 叙述（旧逻辑必选）
        _seg(10, 13.8, "本当に嬉しいの、ありがとう！", "i2", score=88),  # 3.8s 感叹
        _seg(20, 25.0, "长句です。" * 5, "i3", score=90),    # 5s 长句
    ]
    wav, prompt = train_eval.pick_ref_for_text(segs, SOURCES, "やった！")
    assert wav == "/b.wav" and prompt == "本当に嬉しいの、ありがとう！"


def test_pick_ref_long_matches_long() -> None:
    """合成长句 → 优先长 ref。"""
    segs = [
        _seg(0, 4.0, "普通の叙述文です。", "i1", score=95),
        _seg(10, 14.5, "本当に嬉しいの！ありがとう！", "i2", score=88),
        _seg(20, 25.0, "长句です。" * 5, "i3", score=90),
    ]
    wav, _ = train_eval.pick_ref_for_text(segs, SOURCES, "あ" * 90 + "。")
    assert wav == "/c.wav"


def test_pick_ref_never_picks_out_of_api_range() -> None:
    """ref 硬约束 3~10s（api 拒收范围外）：1.5s 感叹段绝不能被选中。"""
    segs = [
        _seg(0, 4.0, "普通の叙述文です。", "i1", score=95),
        _seg(10, 11.5, "うん！", "i2", score=99),   # 感叹但 1.5s——不合格
        _seg(20, 25.0, "长句です。" * 5, "i3", score=90),
    ]
    wav, _ = train_eval.pick_ref_for_text(segs, SOURCES, "やった！")
    assert wav != "/b.wav"   # 即使它是唯一感叹段、分最高


def test_pick_ref_falls_back_when_tier_empty() -> None:
    """无同层候选 → 回落合格片段；空文本不炸。"""
    segs = [_seg(0, 4.0, "普通の叙述文です。", "i1", score=95)]
    wav, prompt = train_eval.pick_ref_for_text(segs, SOURCES, "うん！")
    assert wav == "/a.wav"
    assert prompt == "普通の叙述文です。"
    wav2, _ = train_eval.pick_ref_for_text(segs, SOURCES, "")
    assert wav2 == "/a.wav"


def test_pick_ref_prefers_high_score_same_tier() -> None:
    """同层多条时清晰度分高的胜出。"""
    segs = [
        _seg(0, 4.0, "本当に嬉しいの！ありがとう！", "i1", score=70),
        _seg(10, 14.0, "本当に嬉しいの！ありがとう！", "i2", score=95),
    ]
    wav, _ = train_eval.pick_ref_for_text(segs, SOURCES, "やった！")
    assert wav == "/b.wav"


def test_loudnorm_passthrough_on_error(monkeypatch) -> None:
    """ffmpeg 失败/缺失 → 原样返回，不抛（不阻塞合成主链）。"""
    import subprocess as sp

    def _boom(*a, **k):
        raise FileNotFoundError("no ffmpeg")

    monkeypatch.setattr(sp, "run", _boom)
    data = b"RIFF-fake"
    assert gptsovits.loudnorm_wav(data) == data
