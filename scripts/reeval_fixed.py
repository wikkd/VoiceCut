"""修复后真机重评：v2-clean g8v20 vs A版 g10v10 同卷对比。
验证点：seed 400 不再出现、静音/复读重试生效、detail.json 落盘。
与 phase2_versions.py 同 seed 同卷，结果可与 20261002-162034 基线对齐。
"""
from __future__ import annotations
import json, sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import gptsovits, train_eval

WORKDIR = Path(__file__).resolve().parent.parent / "workdir"
EXP = "鹿目圆-v2-clean"
NAMES = ["鹿目圆"]
SEED = 20261002
KEYS = ("samples", "cer", "cer_med", "sim", "mos", "tiers")
VERSIONS = {
    "v2-clean-g8v20": (r"GPT-SoVITS/GPT_weights_v2ProPlus/鹿目圆-v2-clean-e8.ckpt",
                       r"GPT-SoVITS/SoVITS_weights_v2ProPlus/鹿目圆-v2-clean_e20_s4480.pth"),
    "A版-g10v10": (r"GPT-SoVITS/GPT_weights_v2ProPlus/鹿目圆-ab-full-e10.ckpt",
                    r"GPT-SoVITS/SoVITS_weights_v2ProPlus/鹿目圆-ab-full_e10_s1180.pth"),
}

def main():
    settings = gptsovits.load_settings(WORKDIR)
    out = {"seed": SEED, "exp": EXP, "versions": []}
    for name, (gpt, sov) in VERSIONS.items():
        print(f"== {name} ==", flush=True)
        t0 = time.time()
        w = {"gpt": str(Path(gpt).resolve()), "sovits": str(Path(sov).resolve())}

        def _fn(exp_, text, ref, prompt, lang, attempt=0, _w=w):
            return gptsovits.infer(settings, exp_, text=text, ref_wav=ref,
                                   prompt_text=prompt, text_lang=lang,
                                   prompt_lang=lang, weights=_w,
                                   seed=SEED if attempt == 0 else SEED + attempt,
                                   temperature=1.0, text_split_method="cut5",
                                   log_cb=lambda s: None)

        try:
            r = train_eval.run_eval(settings, EXP, workdir=WORKDIR, limit=30,
                                    weights={"epoch": name, **w},
                                    names=NAMES, infer_fn=_fn, log=print)
        except Exception as exc:
            print(f"  失败: {str(exc)[:200]}", flush=True)
            continue
        if not r:
            continue
        print("  → 中位 %.1f%% 均值 %.1f%% sim %.3f MOS %.2f (%.0fs)"
              % ((r["cer_med"] or 0) * 100, (r["cer"] or 0) * 100, r["sim"] or 0,
                 r["mos"] or 0, time.time() - t0), flush=True)
        out["versions"].append({"name": name, **{k: r[k] for k in KEYS}})
    f = WORKDIR / "training" / f"reeval_fixed_{time.strftime('%Y%m%d-%H%M%S')}.json"
    f.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"结果已写 {f}", flush=True)

if __name__ == "__main__":
    main()
