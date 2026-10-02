"""v2-clean 交叉配对扫描 + 全版本同卷对比（2026-10-02）。

Phase 1：v2-clean 交叉配对 GPT{e4,e6,e8} × SoVITS{e10,e15,e20}（固定 seed 20261002）
Phase 2：四版同卷对比（同一 val、同一 seed）：v2-clean 优胜档 vs A g10v10 vs B e30 vs 旧2799-e15
结果 workdir/training/v2clean_scan_<stamp>.json，不自动改登记。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import gptsovits, train_eval  # noqa: E402

WORKDIR = Path(__file__).resolve().parent.parent / "workdir"
EXP = "鹿目圆-v2-clean"
NAMES = ["鹿目圆"]
SEED = 20261002
KEYS = ("samples", "cer", "cer_med", "sim", "mos", "tiers")

OLD = {
    "A版(ab-full g10v10)": Path(r"GPT-SoVITS/GPT_weights_v2ProPlus/鹿目圆-ab-full-e10.ckpt"),
    "B版(noRyoko e30)": Path(r"GPT-SoVITS/GPT_weights_v2ProPlus/鹿目圆-ab-noRyoko-e30.ckpt"),
    "旧2799-e15": Path(r"GPT-SoVITS/GPT_weights_v2ProPlus/鹿目圆-e15.ckpt"),
}
OLD_SOVITS = {
    "A版(ab-full g10v10)": Path(r"GPT-SoVITS/SoVITS_weights_v2ProPlus/鹿目圆-ab-full_e10_s1180.pth"),
    "B版(noRyoko e30)": Path(r"GPT-SoVITS/SoVITS_weights_v2ProPlus/鹿目圆-ab-noRyoko_e30_s2040.pth"),
    "旧2799-e15": Path(r"GPT-SoVITS/SoVITS_weights_v2ProPlus/鹿目圆_e15_s3570.pth"),
}


def make_infer_fn(settings, weights):
    def _fn(exp_, text, ref, prompt, lang):
        return gptsovits.infer(settings, exp_, text=text, ref_wav=ref,
                               prompt_text=prompt, text_lang=lang,
                               prompt_lang=lang, weights=weights, seed=SEED,
                               temperature=1.0, text_split_method="cut5",
                               log_cb=lambda s: None)
    return _fn


def run_one(settings, weights: dict, tag: str) -> dict | None:
    print(f"== {tag} ==", flush=True)
    t0 = time.time()
    try:
        r = train_eval.run_eval(
            settings, EXP, workdir=WORKDIR, limit=30,
            weights={"epoch": tag, "gpt": str(weights["gpt"]),
                     "sovits": str(weights["sovits"])},
            names=NAMES,
            infer_fn=make_infer_fn(settings, weights),
            log=lambda s: None)
    except Exception as exc:
        print(f"  → 失败: {str(exc)[:120]}", flush=True)
        return None
    if r is None:
        print("  → 无样本", flush=True)
        return None
    tiers = r.get("tiers") or {}
    print("  → CER 中位 %.1f%% 均值 %.1f%% sim %.3f MOS %.2f (%.0fs)"
          % ((r["cer_med"] or 0) * 100, (r["cer"] or 0) * 100, r["sim"] or 0,
             r["mos"] or 0, time.time() - t0), flush=True)
    return r


def main() -> None:
    settings = gptsovits.load_settings(WORKDIR)
    pairs = {p["epoch"]: p for p in train_eval.list_weight_pairs(settings, EXP)}
    print("可用档位:", sorted(pairs.keys()))
    results = {"seed": SEED, "exp": EXP, "pair": [], "versions": []}

    print("== Phase 1: v2-clean 交叉配对 ==", flush=True)
    # GPT ckpt 每 epoch 都有（e1-e8），SoVITS 只存 e5/e10/e15/e20；
    # 配对不受 list_weight_pairs 交集限制——两侧路径独立构造。
    import re as _re
    from pathlib import Path as _Path
    gpt_dir = _Path(pairs[5]["gpt"]).parent
    sov_dir = _Path(pairs[5]["sovits"]).parent
    gpt_of = {}
    for p in gpt_dir.glob("*鹿目圆-v2-clean*.ckpt"):
        m = _re.search(r"e(\d+)", p.name)
        if m:
            gpt_of[int(m.group(1))] = p
    sov_of = {}
    for p in sov_dir.glob("*鹿目圆-v2-clean*.pth"):
        m = _re.search(r"_e(\d+)_", p.name)
        if m:
            sov_of[int(m.group(1))] = p
    print("GPT 档:", sorted(gpt_of), "SoVITS 档:", sorted(sov_of))
    for g in (4, 6, 8):
        for v in (5, 10, 15, 20):
            if g not in gpt_of or v not in sov_of:
                print(f"  跳过 g{g}v{v}（档位缺）", flush=True)
                continue
            tag = f"g{g}v{v}"
            w = {"gpt": str(gpt_of[g]), "sovits": str(sov_of[v])}
            r = run_one(settings, w, tag)
            if r:
                results["pair"].append({"gpt": g, "sovits": v, "tag": tag,
                                        **{k: r[k] for k in KEYS}})
    scored = [x for x in results["pair"] if x.get("cer_med") is not None]
    if scored:
        best = min(scored, key=lambda x: (x["cer_med"], -(x["mos"] or 0)))
        results["best"] = best
        print(f"[Phase1] 优胜: GPT e{best['gpt']} × SoVITS e{best['sovits']}（CER 中位 {best['cer_med']*100:.1f}%）", flush=True)
        bw = {"gpt": str(gpt_of[best["gpt"]]), "sovits": str(sov_of[best["sovits"]])}
    else:
        print("Phase1 全灭，退出", flush=True)
        return

    print("== Phase 2: 全版本同卷对比 ==", flush=True)
    bw_entry = {"tag": "v2-clean-优胜", "gpt": str(bw["gpt"]), "sovits": str(bw["sovits"])}
    for name, wdict in [("v2-clean-优胜", bw_entry)] + [
            (k, {"gpt": str(v), "sovits": str(OLD_SOVITS[k])}) for k, v in OLD.items()]:
        r = run_one(settings, wdict, name)
        if r:
            results["versions"].append({"name": name,
                                        **{k: r[k] for k in KEYS}})

    out = WORKDIR / "training" / f"v2clean_scan_{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"结果已写 {out}", flush=True)


if __name__ == "__main__":
    main()
