"""扩容 val 重评：60 条（冻结 val 138 条里分层轮转取 60），g4v15 vs v2-clean g8v20 同卷同 seed。
结论稳定性验证：30 条的小样本数字在 60 条下是否复现。"""
import sys, json, time
sys.path.insert(0, r"C:\Users\FrostStarInquire\Desktop\VoiceCut")
from pathlib import Path
WORKDIR = Path(r"C:\Users\FrostStarInquire\Desktop\VoiceCut\workdir")
from app import gptsovits, train_eval

settings = gptsovits.load_settings(WORKDIR)
EXP = "鹿目圆-v3-final"
NAMES = ["鹿目圆"]
SEED = 20261002
KEYS = ("samples", "cer", "cer_med", "sim", "mos", "tiers")
VERSIONS = {
    "v3final-g4v15": (r"GPT-SoVITS/GPT_weights_v2ProPlus/鹿目圆-v3-final-e4.ckpt",
                      r"GPT-SoVITS/SoVITS_weights_v2ProPlus/鹿目圆-v3-final_e15_s4965.pth"),
    "v2clean-g8v20": (r"GPT-SoVITS/GPT_weights_v2ProPlus/鹿目圆-v2-clean-e8.ckpt",
                      r"GPT-SoVITS/SoVITS_weights_v2ProPlus/鹿目圆-v2-clean_e20_s4480.pth"),
}

def main():
    out = {"seed": SEED, "limit": 60, "versions": []}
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
            r = train_eval.run_eval(settings, EXP, workdir=WORKDIR, limit=60,
                                    weights={"epoch": name, **w},
                                    names=NAMES, infer_fn=_fn, log=print)
        except Exception as exc:
            print(f"  失败: {str(exc)[:160]}", flush=True)
            continue
        if not r:
            continue
        print("  → 中位 %.1f%% 均值 %.1f%% sim %.3f MOS %.2f (%.0fs)"
              % ((r["cer_med"] or 0)*100, (r["cer"] or 0)*100, r["sim"] or 0,
                 r["mos"] or 0, time.time()-t0), flush=True)
        out["versions"].append({"name": name, **{k: r[k] for k in KEYS}})
    f = WORKDIR / "training" / f"reeval60_{time.strftime('%Y%m%d-%H%M%S')}.json"
    f.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"结果已写 {f}", flush=True)

if __name__ == "__main__":
    main()
