"""ref 智能选择 + 响度归一（2026-10-02 感叹/长句 ref 匹配优化）。"""
from __future__ import annotations

import os
from types import SimpleNamespace

import numpy as np
import soundfile as sf

from app import gptsovits, train_eval


def _seg(start, end, text, item_id="i1", score=None, source_name=""):
    return SimpleNamespace(start=start, end=end, text=text, item_id=item_id,
                           score=score, source_name=source_name)


def _mk_src(tmp_path, item_id: str, seconds: float = 30.0) -> str:
    """素材级整条 wav（与生产 sources 同粒度），内容带秒标记便于对位断言。"""
    sr = 16000
    src = tmp_path / f"{item_id}.wav"
    n = int(sr * seconds)
    data = (np.tile(np.arange(sr), n // sr + 1)[:n] % 1000).astype("float32") / 1000.0
    sf.write(src, data, sr)
    return str(src)


def _setup(tmp_path):
    """三条素材：i1=4s 叙述（q95）、i2=3.8s 感叹（q96）、i3=5s 长句（q90）。

    分数均 ≥93 过底噪过滤线（零样本克隆会连 ref 底噪学进输出，低分段
    先被 clean 池筛掉）；「整池低分放宽」路径由 test_pick_ref_low_scores_fallback 覆盖。"""
    sources = {k: _mk_src(tmp_path, k) for k in ("i1", "i2", "i3")}
    segs = [
        _seg(0, 4.0, "普通の叙述文です。", "i1", score=95),
        _seg(10, 13.8, "本当に嬉しいの、ありがとう！", "i2", score=96),  # 3.8s 感叹
        _seg(20, 25.0, "长句です。" * 5, "i3", score=90),
    ]
    return segs, sources


def test_pick_ref_low_scores_fallback(tmp_path) -> None:
    """整池分数低于 93（BGM 残留/混响嫌疑）→ 放宽过滤照常选，不硬拒绝。"""
    sources = {k: _mk_src(tmp_path, k) for k in ("i1",)}
    segs = [_seg(0, 4.0, "普通の叙述文です。", "i1", score=80)]
    wav, _ = train_eval.pick_ref_for_text(segs, sources, "テストです。",
                                          ref_dir=tmp_path / "rc")
    assert wav.endswith("ref_i1_0.00_4.00.wav")


def test_pick_ref_exclaim_matches_exclaim(tmp_path) -> None:
    """合成感叹句 → 优先选同层（感叹）ref，而不是时长更贴近 4s 的叙述段。
    注意 tier_of 感叹层上限 4s，ref 须 3~10s 合格 → 3~4s 感叹段。"""
    segs, sources = _setup(tmp_path)
    wav, prompt = train_eval.pick_ref_for_text(segs, sources, "やった！",
                                               ref_dir=tmp_path / "rc")
    assert wav.endswith("ref_i2_10.00_13.80.wav")
    assert prompt == "本当に嬉しいの、ありがとう！"


def test_pick_ref_long_matches_long(tmp_path) -> None:
    """合成长句 → 优先长 ref。"""
    segs, sources = _setup(tmp_path)
    segs[2] = _seg(20, 25.0, "长句です。" * 5, "i3", score=94)  # 过底噪线
    wav, _ = train_eval.pick_ref_for_text(segs, sources, "あ" * 90 + "。",
                                          ref_dir=tmp_path / "rc")
    assert wav.endswith("ref_i3_20.00_25.00.wav")


def test_pick_ref_never_picks_out_of_api_range(tmp_path) -> None:
    """ref 硬约束 3~10s（api 拒收范围外）：1.5s 感叹段绝不能被选中。"""
    sources = {k: _mk_src(tmp_path, k) for k in ("i1", "i2", "i3")}
    segs = [
        _seg(0, 4.0, "普通の叙述文です。", "i1", score=95),
        _seg(10, 11.5, "うん！", "i2", score=99),   # 感叹但 1.5s——不合格
        _seg(20, 25.0, "长句です。" * 5, "i3", score=90),
    ]
    wav, _ = train_eval.pick_ref_for_text(segs, sources, "やった！",
                                          ref_dir=tmp_path / "rc")
    assert "i2_10.00_11.50" not in wav   # 即使它是唯一感叹段、分最高


def test_pick_ref_falls_back_when_tier_empty(tmp_path) -> None:
    """无同层候选 → 回落合格片段；空文本不炸。"""
    sources = {k: _mk_src(tmp_path, k) for k in ("i1", "i2", "i3")}
    segs = [_seg(0, 4.0, "普通の叙述文です。", "i1", score=95)]
    wav, prompt = train_eval.pick_ref_for_text(segs, sources, "うん！",
                                               ref_dir=tmp_path / "rc")
    assert wav.endswith("ref_i1_0.00_4.00.wav")
    assert prompt == "普通の叙述文です。"
    wav2, _ = train_eval.pick_ref_for_text(segs, sources, "",
                                           ref_dir=tmp_path / "rc")
    assert wav2.endswith("ref_i1_0.00_4.00.wav")


def test_pick_ref_prefers_high_score_same_tier(tmp_path) -> None:
    """同层多条时清晰度分高的胜出。"""
    sources = {k: _mk_src(tmp_path, k) for k in ("i1", "i2")}
    segs = [
        _seg(0, 4.0, "本当に嬉しいの、ありがとう！", "i1", score=70),
        _seg(10, 14.0, "本当に嬉しいの、ありがとう！", "i2", score=95),
    ]
    wav, _ = train_eval.pick_ref_for_text(segs, sources, "やった！",
                                          ref_dir=tmp_path / "rc")
    assert wav.endswith("ref_i2_10.00_14.00.wav")


def test_pick_ref_slices_real_wav(tmp_path) -> None:
    """切出的 ref 是真实 wav：时长=片段区间、内容对位、二次调用走缓存。"""
    sr = 16000
    src = tmp_path / "src.wav"
    data = (np.arange(sr * 10) % 1000).astype("float32") / 1000.0
    sf.write(src, data, sr)
    segs = [_seg(2.0, 6.0, "4秒片段", "i1", score=90)]
    sources = {"i1": str(src)}
    wav, _ = train_eval.pick_ref_for_text(segs, sources, "あ" * 30,
                                          ref_dir=tmp_path / "rc")
    cut, cut_sr = sf.read(wav)
    assert cut_sr == sr and abs(len(cut) / cut_sr - 4.0) < 0.05
    assert abs(float(cut[0]) - data[int(2.0 * sr)]) < 1e-3   # 起点 2s 对位
    m1 = os.path.getmtime(wav)
    train_eval.pick_ref_for_text(segs, sources, "あ" * 30, ref_dir=tmp_path / "rc")
    assert os.path.getmtime(wav) == m1   # 缓存命中不再写


def test_loudnorm_passthrough_on_error(monkeypatch) -> None:
    """ffmpeg 失败/缺失 → 原样返回，不抛（不阻塞合成主链）。"""
    import subprocess as sp

    def _boom(*a, **k):
        raise FileNotFoundError("no ffmpeg")

    monkeypatch.setattr(sp, "run", _boom)
    data = b"RIFF-fake"
    assert gptsovits.loudnorm_wav(data) == data


def test_pick_ref_zh_text_uses_chinese_rate(tmp_path) -> None:
    """中文合成文本按 6 字/秒估时长：50 字 ≈ 8.3s → long 层，选中 9s 中文长句段。
    若沿用日文 9 字/秒（≈5.6s → normal 层）会错选 4s 叙述段。"""
    sources = {k: _mk_src(tmp_path, k) for k in ("i1", "i2", "i3")}
    segs = [
        _seg(0, 4.0, "普通の叙述文です。", "i1", score=95),
        _seg(10, 13.8, "本当に嬉しいの、ありがとう！", "i2", score=88),
        _seg(20, 29.0, "这是很长的中文叙述文本，" * 3, "i3", score=94),  # 9s 中文长句
    ]
    wav, prompt = train_eval.pick_ref_for_text(segs, sources, "今" * 50,
                                               ref_dir=tmp_path / "rc")
    assert wav.endswith("ref_i3_20.00_29.00.wav")
    assert prompt == "这是很长的中文叙述文本，" * 3


def test_pick_ref_prefers_studio_source(tmp_path) -> None:
    """录音棚来源素材（游戏语音）优先于 TV 素材——TV 素材即使静态底噪低，
    混响尾/房间反射也会被零样本克隆学进输出（2026-10-06 决定性实验：
    同文本 TV 3s ref → 输出 floor 0.0108 毛躁；游戏 9.3s ref → 0.0000）。

    测试素材：TV 段垫白噪声（模拟房间底噪，floor 高）；studio 段纯正弦
    （floor 低）——双重过滤（来源惩罚 + 底噪门）都指向 studio。"""
    sr = 16000
    for k, noise in (("tv", 0.02), ("studio", 0.0)):
        n = sr * 30
        t = (np.arange(n) % sr).astype("float32") / 1000.0 * 0.3
        if noise:
            rng = np.random.default_rng(7)
            t = t + rng.normal(0, noise, n).astype("float32")
        sf.write(tmp_path / f"{k}.wav", t, sr)
    sources = {"tv": str(tmp_path / "tv.wav"), "studio": str(tmp_path / "studio.wav")}
    segs = [
        _seg(0, 5.0, "普通の叙述文です。", "tv", score=99),          # TV 高分但非录音棚+带噪
        _seg(10, 15.0, "ゲームのセリフです、普通の長さ。", "studio", score=95,
             source_name="Genshin_荧JP增量01"),                       # 录音棚来源
    ]
    wav, prompt = train_eval.pick_ref_for_text(segs, sources, "テストです、普通です。",
                                               ref_dir=tmp_path / "rc")
    assert wav.endswith("ref_studio_10.00_15.00.wav")
    assert prompt == "ゲームのセリフです、普通の長さ。"


def test_pick_ref_drama_vocal_beats_game(tmp_path) -> None:
    """声线定案（2026-10-06 用户实听）：广播剧人声版（圆本尊）优先于游戏素材
    （荧声线≠圆声线）——录音棚池内部分层：_人声/_降噪 > 游戏 > 非录音棚。"""
    sr = 16000
    for k in ("game", "drama"):
        n = sr * 30
        t = (np.arange(n) % sr).astype("float32") / 1000.0 * 0.3
        sf.write(tmp_path / f"{k}.wav", t, sr)
    sources = {k: str(tmp_path / f"{k}.wav") for k in ("game", "drama")}
    segs = [
        # 游戏段时长更贴近 4s 测试文本、分更高——但声线层输给广播剧
        _seg(0, 5.0, "ゲームのセリフ。", "game", score=99,
             source_name="Genshin_荧JP增量01"),
        _seg(10, 15.5, "えっと、今日はね、ちょっとだけ特別な気がするんだ。",
             "drama", score=95, source_name="【魔圆】广播剧CD01_人声"),
    ]
    wav, prompt = train_eval.pick_ref_for_text(segs, sources, "テストです、普通です。",
                                               ref_dir=tmp_path / "rc")
    assert wav.endswith("ref_drama_10.00_15.50.wav")
