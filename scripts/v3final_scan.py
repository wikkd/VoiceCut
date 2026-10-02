"""v3-final 交叉配对扫描 + 与 v2-clean 同卷对比（2026-10-02）。

评估集：v3-final 冻结 val（frozen_val_鹿目圆-v3-final.txt，导出时 5% 抽取），
所有候选档 + v2-clean 优胜档在同一份 val、同一 seed 上评——跨版本可比。

Phase 1：v3-final 交叉配对 GPT{e4,e6,e8} × SoVITS{e10,e15,e20}（9 组）
Phase 2：Phase1 优胜 vs v2-clean g8v20 同卷对比
结果 workdir/training/v3final_scan_<stamp>.json，不自动改登记。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import gptsovits, train_eval  # noqa: E402

WORKDIR = Path(__file__).resolve().parent.parent / "workdir"
EXP = "鹿目圆-v3-final"
NAMES = ["鹿目圆"]
SEED = 20261002
KEYS = ("samples", "cer", "cer_med", "sim", "mos", "tiers")

ROOT = Path("GPT-SoVITS")
GPT = {e: ROOT / f"GPT_weights_v2ProPlus/鹿目圆-v3-final-e{e}.ckpt" for e in (4, 6, 8)}
SOV = {e: ROOT / f"SoVITS_weights_v2ProPlus/鹿目圆-v3-final_e{e}_s{e*331}.pth"
       for e in (10, 15, 20)}
V2CLEAN = (ROOT / "GPT_weights_v2ProPlus/鹿目圆-v2-clean-e8.ckpt",
           ROOT / "SoVITS_weights_v2ProPlus/鹿目圆-v2-clean_e20_s4480.pth")


def make_infer_fn(settings, weights):
    def _fn(exp_, text, ref, prompt, lang, attempt=0):
        return gptsovits.infer(settings, exp_, text=text, ref_wav=ref,
                               prompt_text=prompt, text_lang=lang,
                               prompt_lang=lang, weights=weights,
                               seed=SEED if attempt == 0 else SEED + attempt,
                               temperature=1.0, text_split_method="cut5",
                               log_cb=lambda s: None)
    return _fn


def run_one(settings, gpt: Path, sov: Path, tag: str) -> dict | None:
    print(f"== {tag} ==", flush=True)
    t0 = time.time()
    w = {"gpt": str(gpt.resolve()), "sovits": str(sov.resolve())}
    try:
        r = train_eval.run_eval(
            settings, EXP, workdir=WORKDIR, limit=30,
            weights={"epoch": tag, **w},
            names=NAMES,
            infer_fn=make_infer_fn(settings, w),
            log=print)
    except Exception as exc:
        print(f"  → 失败: {str(exc)[:160]}", flush=True)
        return None
    if r is None:
        print("  → 无样本", flush=True)
        return None
    print("  → CER 中位 %.1f%% 均值 %.1f%% sim %.3f MOS %.2f (%.0fs)"
          % ((r["cer_med"] or 0) * 100, (r["cer"] or 0) * 100, r["sim"] or 0,
             r["mos"] or 0, time.time() - t0), flush=True)
    return r


def main() -> None:
    settings = gptsovits.load_settings(WORKDIR)
    results = {"seed": SEED, "exp": EXP, "pair": [], "versions": []}

    print("== Phase 1: v3-final 交叉配对 ==", flush=True)
    for g in GPT:
        for v in SOV:
            tag = f"g{g}v{v}"
            r = run_one(settings, GPT[g], SOV[v], tag)
            if r:
                results["pair"].append({"tag": tag, **{k: r[k] for k in KEYS}})

    scored = [x for x in results["pair"] if x.get("cer_med") is not None]
    if scored:
        best = min(scored, key=lambda x: (x["cer_med"], -(x["mos"] or 0)))
        results["best"] = best
        print(f"[Phase1] 优胜: {best['tag']}（CER 中位 {best['cer_med']*100:.1f}%）",
              flush=True)
        gnum = int(best["tag"][1:best["tag"].index("v")])
        vnum = int(best["tag"][best["tag"].index("v") + 1:])
        print("\n== Phase 2: 与 v2-clean 同卷对比 ==", flush=True)
        r = run_one(settings, V2CLEAN[0], V2CLEAN[1], "v2clean-g8v20")
        if r:
            results["versions"].append({"name": "v2-clean-g8v20",
                                        **{k: r[k] for k in KEYS}})
    else:
        print("Phase1 全灭，退出", flush=True)

    out = WORKDIR / "training" / f"v3final_scan_{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"结果已写 {out}", flush=True)


if __name__ == "__main__":
    main()
