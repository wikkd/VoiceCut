"""训练后自动评估（试金石）：CER / 余弦相似度 / val 采样 / 编排（依赖全注入）。"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from app import train_eval
from app.db import get_conn, insert_training_run


def test_cer_normalization() -> None:
    assert train_eval.cer("こんにちは。", "こんにちは!") == 0.0      # 标点忽略
    assert train_eval.cer("こんにちは", "こんにちは ") == 0.0        # 空白忽略
    assert train_eval.cer("あいう", "あいう") == 0.0
    assert train_eval.cer("あいう", "えお") == 1.0                   # 完全不同
    assert train_eval.cer("あいう", "あい") == 1 / 3
    assert train_eval.cer("", "") == 0.0
    assert train_eval.cer("", "x") == 1.0


def test_cosine() -> None:
    assert train_eval.cosine([1, 0], [1, 0]) == 1.0
    assert train_eval.cosine([1, 0], [0, 1]) == 0.0
    assert train_eval.cosine([2, 0], [8, 0]) == 1.0                  # 方向一致
    assert train_eval.cosine([0, 0], [1, 0]) == 0.0                  # 零向量兜底


def _mk_wav(path: Path, seconds: float) -> None:
    import struct
    import wave

    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"".join(
            struct.pack("<h", int(3000 * ((i // 800 % 2) * 2 - 1)))
            for i in range(int(16000 * seconds))))


def test_pick_val_clips_prefers_3_10s(tmp_path: Path) -> None:
    for name, sec in [("a", 1.0), ("b", 4.0), ("c", 20.0), ("d", 6.0)]:
        _mk_wav(tmp_path / f"{name}.wav", sec)
    (tmp_path / "val_list.txt").write_text(
        f"{tmp_path}/a.wav|spk|ja|短\n"
        f"{tmp_path}/b.wav|spk|ja|合适一\n"
        f"{tmp_path}/c.wav|spk|ja|太长\n"
        f"{tmp_path}/missing.wav|spk|ja|文件没了\n"
        f"{tmp_path}/d.wav|spk|ja|合适二\n", encoding="utf-8")
    clips = train_eval.pick_val_clips(tmp_path, limit=5)
    assert [c["text"] for c in clips] == ["合适一", "合适二"]  # 3~10s 优先、缺文件跳过
    assert train_eval.pick_val_clips(tmp_path / "nope") == []


def test_run_eval_wires_everything(tmp_path: Path, monkeypatch) -> None:
    """编排测试：合成→ASR→声纹全走注入替身；结果均值正确、可入库。"""
    root = tmp_path / "gpt"
    (root / "logs" / "exp1").mkdir(parents=True)
    _mk_wav(root / "logs" / "exp1" / "v1.wav", 4.0)
    _mk_wav(root / "logs" / "exp1" / "v2.wav", 5.0)
    (root / "logs" / "exp1" / "val_list.txt").write_text(
        f"{root}/logs/exp1/v1.wav|spk|ja|一。二。三。\n"
        f"{root}/logs/exp1/v2.wav|spk|ja|四。五。六。\n", encoding="utf-8")
    settings = {"root": str(root), "python": "py", "exp_root": "logs",
                "hq_model": "large-v3"}

    infers = []

    def _infer(exp, text, ref_wav, prompt_text, lang):
        infers.append({"exp": exp, "text": text, "lang": lang})
        return b"RIFF-fake"

    def _asr(path, lang):
        # 模拟重建识别：第二条错一个字
        return "一。二。三。" if path.name.endswith("00.wav") else "四。五。六。错"

    vecs = {"v1.wav": np.array([1.0, 0.0]), "v2.wav": np.array([0.5, 0.5])}

    def _embed(path):
        return vecs.get(path.name, np.array([0.9, 0.1]))   # 合成音频给固定向量

    summary = train_eval.run_eval(
        settings, "exp1", workdir=tmp_path, limit=5,
        infer_fn=lambda exp, text, ref, prompt, lang: _infer(exp, text, ref, prompt, lang),
        asr_fn=_asr, embed_fn=_embed, log=lambda s: None)
    assert summary is not None
    assert summary["samples"] == 2
    assert summary["cer"] == 0.0 or summary["cer"] < 0.5             # 第一条 0、第二条 >0
    assert summary["sim"] is not None and 0 < summary["sim"] <= 1.0
    assert infers[0]["lang"] == "ja" and "一" in infers[0]["text"]
    # 合成音频保留在 eval_<exp>/ 目录（可回放人工抽听）
    assert (Path(summary["dir"]) / "eval_00.wav").read_bytes() == b"RIFF-fake"

    # 入库（与 worker 相同路径）
    conn = get_conn(tmp_path)
    insert_training_run(conn, "exp1", summary["samples"], summary["cer"],
                        summary["sim"], json.dumps(summary["lines"], ensure_ascii=False))
    row = conn.execute("SELECT * FROM training_runs WHERE exp='exp1'").fetchone()
    assert row["samples"] == 2 and row["detail"].startswith("[")

    # 无 val_list → None
    assert train_eval.run_eval({"root": str(root), "exp_root": "logs"}, "exp_none",
                               workdir=tmp_path) is None


def test_run_eval_tolerates_failures(tmp_path: Path) -> None:
    """单条合成失败只跳过该条，不拖垮整体。"""
    root = tmp_path / "gpt"
    (root / "logs" / "exp2").mkdir(parents=True)
    _mk_wav(root / "logs" / "exp2" / "v1.wav", 4.0)
    (root / "logs" / "exp2" / "val_list.txt").write_text(
        f"{root}/logs/exp2/v1.wav|spk|ja|一。二。三。\n", encoding="utf-8")
    settings = {"root": str(root), "exp_root": "logs"}
    summary = train_eval.run_eval(
        settings, "exp2", workdir=tmp_path,
        infer_fn=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("OOM")),
        asr_fn=lambda p, lang: "", embed_fn=lambda p: None,
        log=lambda s: None)
    assert summary is not None and summary["samples"] == 1
    assert summary["cer"] is None and summary["sim"] is None
    assert "OOM" in summary["lines"][0]["error"]


# ── 分层抽样 / 分层指标 / 自动选版 ─────────────────────────────


def test_tier_of() -> None:
    assert train_eval.tier_of("やった！", 2.5) == "exclaim"
    assert train_eval.tier_of("普通の文章です。", 4.0) == "normal"
    assert train_eval.tier_of("ずっと長い文章が続いています" + "、まだ続きます" * 3, 9.5) == "long"
    assert train_eval.tier_of("さやかちゃんは友達", 3.0, names=["さやか"]) == "name"


def test_pick_val_clips_tier_rotation(tmp_path: Path) -> None:
    """四层轮转：感叹句不再被普通句淹没。"""
    rows = []
    # 10 条普通 5s 句 + 3 条感叹 3s 句 + 2 条 9s 长句
    for i in range(10):
        _mk_wav(tmp_path / f"n{i}.wav", 5.0)
        rows.append(f"{tmp_path}/n{i}.wav|spk|ja|普通文{i}です。")
    for i in range(3):
        _mk_wav(tmp_path / f"e{i}.wav", 3.0)
        rows.append(f"{tmp_path}/e{i}.wav|spk|ja|すごい！")
    for i in range(2):
        _mk_wav(tmp_path / f"l{i}.wav", 9.0)
        rows.append(f"{tmp_path}/l{i}.wav|spk|ja|長い文章です" + "、続きます" * 4)
    (tmp_path / "val_list.txt").write_text("\n".join(rows) + "\n", encoding="utf-8")
    clips = train_eval.pick_val_clips(tmp_path, limit=8)
    tiers = [c["tier"] for c in clips]
    # 轮转序 exclaim→normal→long→name，感叹 3 条全部入选且排布均匀
    assert tiers.count("exclaim") == 3
    assert tiers.count("normal") >= 3
    assert tiers.count("long") == 2


def test_list_weight_pairs(tmp_path: Path, monkeypatch) -> None:
    """GPT ckpt × SoVITS pth 同 epoch 配对；同档多 steps 取最新。"""
    import time

    gpt = tmp_path / "GPT_weights_v2"
    sov = tmp_path / "SoVITS_weights_v2"
    gpt.mkdir(); sov.mkdir()
    (gpt / "expA-e10.ckpt").write_bytes(b"x")
    (gpt / "expA-e15.ckpt").write_bytes(b"x")
    (sov / "expA_e10_s100.pth").write_bytes(b"x")
    time.sleep(0.02)
    (sov / "expA_e10_s200.pth").write_bytes(b"x")     # 同 epoch 新 steps → 取它
    (sov / "expA_e15_s250.pth").write_bytes(b"x")
    (sov / "expA_e20_s300.pth").write_bytes(b"x")     # GPT 侧无 e20 → 不成对
    settings = {"root": str(tmp_path), "version": "v2"}
    from app import gptsovits as gptsovits_mod

    monkeypatch.setattr(gptsovits_mod, "_gpt_weight_dir", lambda root, v: gpt)
    monkeypatch.setattr(gptsovits_mod, "_sovits_weight_dir", lambda root, v: sov)
    pairs = train_eval.list_weight_pairs(settings, "expA")
    assert [p["epoch"] for p in pairs] == [10, 15]
    assert pairs[0]["sovits"].endswith("e10_s200.pth")


def test_looks_truncated() -> None:
    assert train_eval._looks_truncated({"text": "一。二。三。四。五。", "hyp": "一。二。"})
    assert not train_eval._looks_truncated({"text": "一。二。三。", "hyp": "一。二。三。"})
    assert not train_eval._looks_truncated({"text": "", "hyp": ""})


def test_run_eval_aborts_when_api_unreachable(tmp_path: Path) -> None:
    """推理服务连不上：整档立即中止，而不是烧完 30 条 × N 档。"""
    calls = {"n": 0}

    def _dead(*a, **k):
        calls["n"] += 1
        raise RuntimeError("<urlopen error [WinError 10061] 由于目标计算机积极拒绝>")

    root = tmp_path / "gpt"
    (root / "logs" / "exp3").mkdir(parents=True)
    _mk_wav(root / "logs" / "exp3" / "v1.wav", 4.0)
    (root / "logs" / "exp3" / "val_list.txt").write_text(
        f"{root}/logs/exp3/v1.wav|spk|ja|一。二。三。\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="推理服务不可用"):
        train_eval.run_eval(
            {"root": str(root), "exp_root": "logs"}, "exp3", workdir=tmp_path,
            infer_fn=_dead, asr_fn=lambda p, lang: "", embed_fn=lambda p: None,
            log=lambda s: None)
    assert calls["n"] == 1


def test_run_eval_passes_weights_to_infer(tmp_path: Path, monkeypatch) -> None:
    """weights 必须真传进合成——否则自动选版每档评的都是同一份权重（噪声）。"""
    seen = []
    root = tmp_path / "gpt"
    (root / "logs" / "expw").mkdir(parents=True)
    _mk_wav(root / "logs" / "expw" / "v1.wav", 4.0)
    (root / "logs" / "expw" / "val_list.txt").write_text(
        f"{root}/logs/expw/v1.wav|spk|ja|一。二。三。\n", encoding="utf-8")

    def _fake_infer(settings, exp, text, ref_wav, prompt_text, lang, weights=None):
        seen.append(weights)
        return b"RIFF"

    monkeypatch.setattr(train_eval, "_default_infer", _fake_infer)
    w = {"epoch": 15, "gpt": "a.ckpt", "sovits": "b.pth"}
    train_eval.run_eval({"root": str(root), "exp_root": "logs"}, "expw",
                        workdir=tmp_path, weights=w,
                        asr_fn=lambda p, lang: "", embed_fn=lambda p: None,
                        log=lambda s: None)
    assert seen and seen[0] == w


# ── 截断重试换 seed / 明细落盘 ───────────────────────────────────


def test_call_infer_dual_protocol() -> None:
    """attempt 关键字：新协议（def (*a, attempt=0)）收到递增 attempt；
    旧 5 参替身 TypeError 回落原样调用——既有测试/脚本不破坏。"""
    seen = []

    def _new(exp, text, ref, prompt, lang, attempt=0):
        seen.append(("new", attempt))
        return b"x"

    def _old(exp, text, ref, prompt, lang):
        seen.append(("old", None))
        return b"y"

    assert train_eval._call_infer(_new, "e", "t", "r", "p", "ja") == b"x"
    assert train_eval._call_infer(_new, "e", "t", "r", "p", "ja",
                                  attempt=2) == b"x"
    assert train_eval._call_infer(_old, "e", "t", "r", "p", "ja") == b"y"
    assert train_eval._call_infer(_old, "e", "t", "r", "p", "ja",
                                  attempt=2) == b"y"
    assert seen == [("new", 0), ("new", 2), ("old", None), ("old", None)]


def test_run_eval_retries_truncated_with_new_attempt(tmp_path: Path) -> None:
    """截断重试必须带递增 attempt（固定 seed 下同参数重试是确定性复读）：
    attempt 0 合成过短 → attempt 1 重试成功，后续样本从 attempt 0 重新开始。"""
    root = tmp_path / "gpt"
    (root / "logs" / "exp4").mkdir(parents=True)
    _mk_wav(root / "logs" / "exp4" / "v1.wav", 6.0)
    _mk_wav(root / "logs" / "exp4" / "v2.wav", 6.0)
    (root / "logs" / "exp4" / "val_list.txt").write_text(
        f"{root}/logs/exp4/v1.wav|spk|ja|一。二。三。四。五。\n"
        f"{root}/logs/exp4/v2.wav|spk|ja|六。七。八。九。十。\n", encoding="utf-8")

    attempts = []

    def _infer(exp, text, ref, prompt, lang, attempt=0):
        attempts.append(attempt)
        # attempt 0 返回极短 wav（<ref 6s 的 60%）触发重试，其余返回正常 4s
        return _mk_wav_bytes(0.5 if attempt == 0 else 4.0)

    summary = train_eval.run_eval(
        {"root": str(root), "exp_root": "logs"}, "exp4", workdir=tmp_path,
        infer_fn=_infer, asr_fn=lambda p, lang: "", embed_fn=lambda p: None,
        log=lambda s: None)
    assert summary is not None and summary["samples"] == 2
    assert attempts == [0, 1, 0, 1]


def _mk_wav_bytes(seconds: float) -> bytes:
    import io as _io
    import struct
    import wave

    buf = _io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        n = int(16000 * seconds)
        w.writeframes(b"".join(
            struct.pack("<h", int(3000 * ((i // 800 % 2) * 2 - 1)))
            for i in range(n)))
    return buf.getvalue()


def test_run_eval_writes_detail_json(tmp_path: Path) -> None:
    """逐句明细落盘 eval_<exp>_*/detail.json——问题定位不用重跑 ASR。"""
    root = tmp_path / "gpt"
    (root / "logs" / "exp5").mkdir(parents=True)
    _mk_wav(root / "logs" / "exp5" / "v1.wav", 4.0)
    (root / "logs" / "exp5" / "val_list.txt").write_text(
        f"{root}/logs/exp5/v1.wav|spk|ja|一。二。三。\n", encoding="utf-8")
    summary = train_eval.run_eval(
        {"root": str(root), "exp_root": "logs"}, "exp5", workdir=tmp_path,
        infer_fn=lambda *a, **k: _mk_wav_bytes(4.0),
        asr_fn=lambda p, lang: "一。二。三。", embed_fn=lambda p: np.array([1.0, 0.0]),
        log=lambda s: None)
    assert summary is not None
    detail = Path(summary["dir"]) / "detail.json"
    assert detail.exists()
    loaded = json.loads(detail.read_text(encoding="utf-8"))
    assert loaded["samples"] == summary["samples"]
    assert loaded["lines"][0]["hyp"] == "一。二。三。"


def test_chars_per_sec_language_aware() -> None:
    """跨语前置：语速假设按文本判语种——假名=日文 9 字/秒，
    无假名有汉字=中文 6 字/秒（日文汉字与中文汉字同区间，假名才是判别特征）。"""
    from app.train_eval import chars_per_sec

    assert chars_per_sec("こんにちは、世界。") == 9.0        # 有假名 → 日文
    assert chars_per_sec("今天天气真好，一起去公园吧！") == 6.0  # 无假名有汉字 → 中文
    assert chars_per_sec("マドカ says 你好") == 9.0          # 假名优先于汉字
    assert chars_per_sec("Hello, world!") == 9.0            # 拉丁沿用日文假设
    assert chars_per_sec("") == 9.0
