"""第二梯队调参扫描：GPT×SoVITS 交叉配对 + 推理参数（2026-10-01）。

Phase 1 交叉配对：GPT{e10,e20,e30} × SoVITS{e10,e20,e30} 全 9 组（含 3 组
同档对照），**同一固定 seed** 下评——消掉采样噪声（当天自动选版教训），
配对差异才可信。CER 主要随 GPT 档走、音色随 SoVITS 档走，两轴最优未必同 epoch。
Phase 2 推理参数：在 Phase 1 优胜配对上扫 temperature × text_split_method
（长句是当前主要误差源，切分/温度都影响长句稳定性）。

结果写 workdir/training/ab_tune_scan_<stamp>.json，不自动改登记——
看完数字人工定夺（噪声意识）。

用法：.venv/Scripts/python.exe scripts/ab_tune_scan.py
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import gptsovits, train_eval  # noqa: E402

WORKDIR = Path(__file__).resolve().parent.parent / "workdir"
EXP = "鹿目圆-ab-full"
NAMES = ["鹿目圆"]
SEED = 20261001  # 固定：所有 run 同一采样噪声，配对可比
KEYS = ("samples", "cer", "cer_med", "sim", "mos", "tiers")


def make_infer_fn(settings, weights: dict, *, temperature: float, split: str):
    def _fn(exp_, text, ref, prompt, lang):
        return gptsovits.infer(settings, exp_, text=text, ref_wav=ref,
                               prompt_text=prompt, text_lang=lang,
                               prompt_lang=lang, weights=weights, seed=SEED,
                               temperature=temperature,
                               text_split_method=split, log_cb=lambda s: None)
    return _fn


def run_one(settings, weights: dict, tag: str, *,
            temperature: float = 1.0, split: str = "cut5") -> dict | None:
    print(f"== {tag} (temp={temperature} split={split}) ==", flush=True)
    t0 = time.time()
    r = train_eval.run_eval(
        settings, EXP, workdir=WORKDIR, limit=30,
        weights={"epoch": tag, "gpt": weights["gpt"], "sovits": weights["sovits"]},
        names=NAMES,
        infer_fn=make_infer_fn(settings, weights, temperature=temperature, split=split),
        log=lambda s: None)
    if r is None:
        print("  → 无样本", flush=True)
        return None
    tiers = r.get("tiers") or {}
    long_med = (tiers.get("long") or {}).get("cer_med")
    ex_med = (tiers.get("exclaim") or {}).get("cer_med")
    print("  → CER 中位 %.1f%% 均值 %.1f%% sim %.3f MOS %.2f | long %.1f%% exclaim %.1f%% (%.0fs)"
          % ((r["cer_med"] or 0) * 100, (r["cer"] or 0) * 100, r["sim"] or 0,
             r["mos"] or 0, (long_med or 0) * 100, (ex_med or 0) * 100,
             time.time() - t0), flush=True)
    return r


def main() -> None:
    settings = gptsovits.load_settings(WORKDIR)
    pairs = {p["epoch"]: p for p in train_eval.list_weight_pairs(settings, EXP)}
    results = {"pair": [], "infer": [], "seed": SEED, "exp": EXP}

    print("== Phase 1: GPT×SoVITS 交叉配对 ==", flush=True)
    for g in (10, 20, 30):
        for v in (10, 20, 30):
            tag = f"g{g}v{v}" + ("-same" if g == v else "")
            w = {"gpt": pairs[g]["gpt"], "sovits": pairs[v]["sovits"]}
            r = run_one(settings, w, tag)
            if r:
                results["pair"].append({"gpt": g, "sovits": v, "tag": tag,
                                        **{k: r[k] for k in KEYS}})
    scored = [x for x in results["pair"] if x["cer_med"] is not None]
    best = min(scored, key=lambda x: (x["cer_med"], -(x["mos"] or 0)))
    bw = {"gpt": pairs[best["gpt"]]["gpt"], "sovits": pairs[best["sovits"]]["sovits"]}
    print(f"\n[Phase1] 优胜配对: GPT e{best['gpt']} × SoVITS e{best['sovits']}"
          f"（CER 中位 {best['cer_med']*100:.1f}%）", flush=True)

    print("\n== Phase 2: 推理参数扫描（优胜配对上） ==", flush=True)
    for temperature, split in ((0.9, "cut5"), (0.8, "cut5"), (1.0, "cut0"), (0.9, "cut0")):
        tag = f"p_t{int(temperature * 10)}_{split}"
        r = run_one(settings, bw, tag, temperature=temperature, split=split)
        if r:
            results["infer"].append({"temperature": temperature, "split": split,
                                     **{k: r[k] for k in KEYS}})

    out = WORKDIR / "training" / f"ab_tune_scan_{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n结果已写 {out}", flush=True)


if __name__ == "__main__":
    main()
