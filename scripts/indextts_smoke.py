"""IndexTTS-2.5 零样本中文冒烟：悠木碧日语 ref → 5 句中文（与 GPT-SoVITS A/B 同句）。

用法（在 index-tts/ 下的 py3.11 venv）：
    python ../scripts/indextts_smoke.py

产物落 workdir/training/ab_zeroshot/，与 GPT-SoVITS 批量产物并排供听感对比。"""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT / "index-tts"
OUT = ROOT / "workdir" / "training" / "ab_zeroshot"
REF = OUT / "refs"

TEXTS = {
    "001": "你好，我是鹿目圆。",
    "002": "太棒了！",
    "003": "今天我们一起去野餐吧，我带了很好吃的点心。",
    "004": "别担心，一切都会好起来的。",
    "005": "原来如此，我终于明白了。",
}


def main() -> None:
    ref = sys.argv[1] if len(sys.argv) > 1 else str(REF / "ref_long_s2fcb819717.wav")
    sys.path.insert(0, str(REPO))
    # 2.5 专属加载器（infer_v2 是 IndexTTS-2.0 的——用它加载 2.5 权重不报错
    # 但语义全错，输出为「语音形状的噪声」，2026-10-06 实锤）
    from indextts.infer_v2_5 import IndexTTS2

    OUT.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    tts = IndexTTS2(cfg_path=str(REPO / "checkpoints" / "config.yaml"),
                    model_dir=str(REPO / "checkpoints"), use_bf16=True)
    print(f"model loaded in {time.time() - t0:.0f}s", flush=True)

    for key, text in TEXTS.items():
        out_path = OUT / f"ix_{key}.wav"
        t = time.time()
        tts.infer(spk_audio_prompt=ref, text=text, lang="ZH",
                  output_path=str(out_path))
        dur = sf_duration(out_path)
        print(f"{key} | {time.time() - t:5.1f}s | out {dur:.1f}s | {text}", flush=True)


def sf_duration(p: Path) -> float:
    import soundfile as sf

    return sf.info(str(p)).duration


if __name__ == "__main__":
    main()
