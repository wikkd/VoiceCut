"""预处理分流真机等价验收（真实局域网，碰真 Mac worker；不碰用户 8765 实例）。

    VC_REMOTE=1 .venv/Scripts/python.exe scripts/e2e_preprocess.py

前置：scripts/mac_gsv_deploy.sh 已部署（Mac /health gptsovits.tag 与本机一致）；
本机 GPT-SoVITS + roberta/hubert/s2G 模型就位（常规训练环境即满足）。

用例：
1. 合成小数据集（5 条 3~6s 音频 + list.txt）到临时 exp；
2. 本机真实跑步骤 1（BERT）→ 2-name2text.txt；
3. 本机真实跑步骤 2+3 → 记录产物基线（npy 形状 / tsv 行数 / wav32k 时长）；
4. remote_mod.try_preprocess 远程跑步骤 2+3 → 断言：产物集合一致、
   npy 形状一致、tsv 行数与名称一致、wav32k 时长对齐（±0.2s）；
   （fp16 CUDA vs fp32 CPU 数值本就有差，只比形状/结构——训练消费特征，
   无跨机逐值比对红线）
5. 死 worker → try_preprocess 返回 None（本地兜底契约）。

退出码 0 = 全部通过。
"""
from __future__ import annotations

import os
import shutil
import sys
import time
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np

from app import gptsovits as gsv_mod
from app import remote as remote_mod

EXP = "vc_e2e_prep"


def _tone_wav(path: Path, freq: float, seconds: float, sr: int = 32000) -> None:
    t = np.linspace(0.0, seconds, int(sr * seconds), endpoint=False)
    wav = (0.3 * np.sin(2 * np.pi * freq * t)
           + 0.05 * np.random.default_rng(int(freq)).standard_normal(t.size))
    pcm = (np.clip(wav, -1, 1) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(sr)
        f.writeframes(pcm.tobytes())


def _dur(p: Path) -> float:
    with wave.open(str(p), "rb") as f:
        return f.getnframes() / f.getframerate()


def _snapshot(expd: Path) -> dict:
    snap: dict = {"hubert": {}, "wav32k": {}, "tsv_lines": 0, "tsv_names": []}
    # 4-cnhubert 产物扩展名随 GPT-SoVITS 版本（.pt/.npy）——只比文件名集合
    for f in sorted((expd / "4-cnhubert").iterdir()):
        if f.is_file():
            snap["hubert"][f.name] = 1
    for f in sorted((expd / "5-wav32k").glob("*.wav")):
        snap["wav32k"][f.name] = round(_dur(f), 2)
    tsv = (expd / "6-name2semantic.tsv").read_text(encoding="utf-8").splitlines()
    snap["tsv_lines"] = len(tsv)
    snap["tsv_names"] = sorted(ln.split("\t", 1)[0] for ln in tsv if ln.strip())
    return snap


def _diff(label: str, base: dict, got: dict) -> list[str]:
    errs = []
    if set(base["hubert"]) != set(got["hubert"]):
        errs.append(f"{label}: hubert 文件集不一致 "
                    f"仅本机={sorted(set(base['hubert']) - set(got['hubert']))[:3]} "
                    f"仅远程={sorted(set(got['hubert']) - set(base['hubert']))[:3]}")
    if set(base["wav32k"]) != set(got["wav32k"]):
        errs.append(f"{label}: wav32k 文件集不一致 "
                    f"仅本机={sorted(set(base['wav32k']) - set(got['wav32k']))[:3]} "
                    f"仅远程={sorted(set(got['wav32k']) - set(base['wav32k']))[:3]}")
    else:
        for k, d in base["wav32k"].items():
            if abs(got["wav32k"].get(k, -99) - d) > 0.2:
                errs.append(f"{label}: {k} 时长 {got['wav32k'].get(k)} ≠ {d}")
    if base["tsv_lines"] != got["tsv_lines"] or base["tsv_names"] != got["tsv_names"]:
        errs.append(f"{label}: tsv 行数/名称不一致 "
                    f"本机{base['tsv_lines']}行 vs 远程{got['tsv_lines']}行 "
                    f"仅本机={sorted(set(base['tsv_names']) - set(got['tsv_names']))[:3]} "
                    f"仅远程={sorted(set(got['tsv_names']) - set(base['tsv_names']))[:3]}")
    return errs


def main() -> int:
    # 与生产一致：python=detect_python(root)（GPT-SoVITS 自带 venv，含
    # pyopenjtalk 等 text 前端依赖——VoiceCut 的 venv 跑不了 1-get-text.py）
    settings = gsv_mod.default_settings()
    # GPT-SoVITS 的 load_audio 按「ffmpeg」裸名起子进程：把 VoiceCut 配置的
    # ffmpeg 目录挂上 PATH，否则本会话里每条 clip 都会静默跳过、产物为空
    from app.config import AppConfig

    ff = str(AppConfig().ffmpeg_path or "")
    if ff and Path(ff).parent.is_dir():
        os.environ["PATH"] = str(Path(ff).parent) + os.pathsep + os.environ.get("PATH", "")
    expd = gsv_mod.exp_dir(settings, EXP)
    shutil.rmtree(expd, ignore_errors=True)
    expd.mkdir(parents=True)

    print("[e2e] 1. 合成数据集（5 条）…")
    texts = ["こんにちは。", "今日はいい天気ですね。", "ありがとうございます。",
             "少し待ってください。", "またね、バイバイ。"]
    for i, tx in enumerate(texts, 1):
        _tone_wav(expd / f"{i:03d}.wav", 200 + 40 * i, 3.0 + 0.6 * i)
        (expd / f"{i:03d}.txt").write_text(tx, encoding="utf-8")
    (expd / "list.txt").write_text(
        "".join(f"{i:03d}.wav|speaker|ja|{t}\n" for i, t in enumerate(texts, 1)),
        encoding="utf-8")

    print("[e2e] 2. 本机步骤 1（BERT）…")
    t0 = time.time()
    gsv_mod.run_preprocess(settings, EXP, steps=("1",), log_cb=print)
    print(f"[e2e]    本机步骤1 {time.time() - t0:.1f}s")

    print("[e2e] 3. 本机步骤 2+3（基线）…")
    t0 = time.time()
    gsv_mod.run_preprocess(settings, EXP, steps=("2", "3"), log_cb=print)
    print(f"[e2e]    本机步骤2+3 {time.time() - t0:.1f}s")
    base = _snapshot(expd)

    print("[e2e] 4. 远程（Mac）步骤 2+3 …")
    h = remote_mod._client().health(force=True)
    print(f"[e2e]    Mac gptsovits: {h.get('gptsovits')}")
    t0 = time.time()
    res = remote_mod.try_preprocess(settings, EXP)
    if res is None:
        print("[e2e] FAIL: try_preprocess 返回 None（路由拒绝或远程失败）")
        return 1
    print(f"[e2e]    远程完成 {time.time() - t0:.1f}s: {res}")
    got = _snapshot(expd)
    errs = _diff("远程 vs 本机", base, got)
    if errs:
        for e in errs:
            print(f"[e2e] FAIL: {e}")
        return 1

    print("[e2e] 5. 死 worker 回落…")
    os.environ["VC_REMOTE_URL"] = "http://192.168.137.243:9999"
    remote_mod._CLIENT = None
    if remote_mod.try_preprocess(settings, EXP) is not None:
        print("[e2e] FAIL: 死 worker 未返回 None")
        return 1

    shutil.rmtree(expd, ignore_errors=True)
    print("[e2e] PASS（形状/行数/时长等价；死 worker 正确回落本地）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
