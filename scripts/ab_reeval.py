"""离线重跑 A/B 自动选版评估 + 旧版同卷评测（2026-10-01 weights 传递修复后）。

背景：run_eval 的 weights 参数此前没传进 infer → 白天任务里的自动选版
每档评的都是 discover_weights 的最新档（e30），档位差异全是采样噪声
（voicecut.log 全天只有 2 次 api 启动即证据）。本脚本用修复后的代码：
  1. A/B 各 6 档逐档评估（start_api 按权重指纹每档真重启）
  2. 旧版交付模型（鹿目圆-e15.ckpt + _e15_s3570.pth，09-30 12:44 配对）
     在 A 的冻结 val 上同卷评测 → 新旧提升的严格口径
  3. 清掉噪声产生的 -best 行，写入真实 best，刷新 weight_registry

用法：.venv/Scripts/python.exe scripts/ab_reeval.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import db as db_mod  # noqa: E402
from app import gptsovits, train_eval  # noqa: E402

WORKDIR = Path(__file__).resolve().parent.parent / "workdir"
ROOT = Path(__file__).resolve().parent.parent / "GPT-SoVITS"
EXPS = ["鹿目圆-ab-full", "鹿目圆-ab-noRyoko"]
NAMES = ["鹿目圆"]
OLD = {"epoch": "old15",
       "gpt": str(ROOT / "GPT_weights_v2ProPlus" / "鹿目圆-e15.ckpt"),
       "sovits": str(ROOT / "SoVITS_weights_v2ProPlus" / "鹿目圆_e15_s3570.pth")}
KEYS = ("samples", "cer", "cer_med", "sim", "mos", "tiers")


def eval_one(exp: str, weights: dict | None) -> dict | None:
    tag = f"e{weights['epoch']}" if weights and "epoch" in weights else "cur"
    print(f"== {exp} {tag} ==", flush=True)
    r = train_eval.run_eval(gptsovits.load_settings(WORKDIR), exp,
                            workdir=WORKDIR, limit=30, weights=weights,
                            names=NAMES, log=lambda s: print(" ", s, flush=True))
    if r:
        print("  → CER 中位 %.1f%% 均值 %.1f%% sim %.3f MOS %.2f"
              % ((r["cer_med"] or 0) * 100, (r["cer"] or 0) * 100,
                 r["sim"] or 0, r["mos"] or 0), flush=True)
    return r


def rebook_best(conn, exp: str, rows: list[dict]) -> dict | None:
    """清噪声 -best 行 → 按真实档位结果重写 best 与 weight_registry。"""
    conn.execute("DELETE FROM training_runs WHERE exp=?", (f"{exp}-best",))
    conn.execute("UPDATE weight_registry SET is_best=0 WHERE exp=?", (exp,))
    if not rows:
        return None
    best = min(rows, key=lambda x: (x["cer_med"], -(x["mos"] or 0)))
    db_mod.insert_training_run(
        conn, f"{exp}-best", best["summary"]["samples"],
        best["summary"]["cer"], best["summary"]["sim"],
        json.dumps({"best_epoch": best["epoch"], "lines": best["summary"]["lines"]},
                   ensure_ascii=False),
        meta=json.dumps({"kind": "auto_best_pick", "best_epoch": best["epoch"],
                         "exp": exp, "reeval": "2026-10-01"}, ensure_ascii=False))
    for kind in ("gpt", "sovits"):
        db_mod.register_weight(conn, best[kind], exp, kind, epoch=best["epoch"],
                               cer_med=best["cer_med"], sim=best["sim"],
                               mos=best["mos"], is_best=True)
    for r in rows:  # 非最佳档也挂上指标（is_best=0）
        if r["epoch"] == best["epoch"]:
            continue
        for kind in ("gpt", "sovits"):
            db_mod.register_weight(conn, r[kind], exp, kind, epoch=r["epoch"],
                                   cer_med=r["cer_med"], sim=r["sim"],
                                   mos=r["mos"])
    conn.commit()
    print(f"[{exp}] 推荐 e{best['epoch']}（CER 中位 {best['cer_med']*100:.1f}%）", flush=True)
    return best


def main() -> None:
    conn = db_mod.get_conn(WORKDIR)
    bests: dict[str, dict] = {}
    for exp in EXPS:
        settings = gptsovits.load_settings(WORKDIR)
        rows = []
        for p in train_eval.list_weight_pairs(settings, exp):
            r = eval_one(exp, {"epoch": p["epoch"], "gpt": p["gpt"], "sovits": p["sovits"]})
            if r:
                rows.append({**p, "epoch": p["epoch"],
                             **{k: r[k] for k in KEYS}, "summary": r})
        b = rebook_best(conn, exp, rows)
        if b:
            bests[exp] = b

    print("\n== 旧版 2799-e15 在 A 冻结 val 上的同卷评测 ==", flush=True)
    r_old = eval_one("鹿目圆-ab-full", OLD)
    if r_old:
        db_mod.insert_training_run(
            conn, "鹿目圆-2799old-e15", r_old["samples"], r_old["cer"],
            r_old["sim"],
            json.dumps(r_old["lines"], ensure_ascii=False),
            meta=json.dumps({"kind": "cross_eval", "val": "frozen_val_鹿目圆-ab-full",
                             "gpt": OLD["gpt"], "sovits": OLD["sovits"]},
                            ensure_ascii=False))
        conn.commit()

    print("\n===== 汇总 =====")
    for exp, b in bests.items():
        print(f"{exp}: 最佳 e{b['epoch']} CER 中位 {b['cer_med']*100:.1f}% "
              f"均值 {(b['cer'] or 0)*100:.1f}% sim {b['sim']} MOS {b['mos']}")
    if r_old:
        print(f"旧版 2799-e15（同卷）: CER 中位 {(r_old['cer_med'] or 0)*100:.1f}% "
              f"均值 {(r_old['cer'] or 0)*100:.1f}% sim {r_old['sim']} MOS {r_old['mos']}")


if __name__ == "__main__":
    main()
