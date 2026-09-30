"""重跑 e15 新权重的训练后评估（val 集重建 → CER + 声纹相似度）。

 tonight 的 6fe48c01b9f7 训练完成时 evaluate 吃的是旧 e40（discover_weights 按
 epoch 号选中的历史 bug）。服务重启后角色已正确注册 e15——本脚本直接调用
 train_eval.run_eval 重评，并把 e40 那次同句结果并排打印。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import gptsovits as gptsovits_mod  # noqa: E402
from app import train_eval  # noqa: E402
from app.config import AppConfig  # noqa: E402


def main() -> None:
    cfg = AppConfig(workdir=ROOT / "workdir")
    settings = gptsovits_mod.load_settings(cfg.workdir)
    exp = "鹿目圆"
    print("重评 exp:", exp, flush=True)
    t0 = time.time()
    summary = train_eval.run_eval(settings, exp, workdir=cfg.workdir, log=lambda s: print(" ", s, flush=True))
    if not summary:
        print("无可用 val 样本")
        return
    print(f"\n==== e15 重评结果（耗时 {time.time()-t0:.0f}s）====")
    print(f"CER {summary['cer']*100:.1f}% · 声纹相似度 {summary['sim']:.3f}（{summary['samples']} 条）")
    for ln in summary.get("lines", []):
        print(f"  {ln['wav']}: CER {ln.get('cer')} sim {ln.get('sim')} :: {ln['text'][:40]}")

    out = cfg.workdir / "training" / f"eval_{exp}" / "reeval_e15_summary.json"
    out.write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    print("已存:", out)


if __name__ == "__main__":
    main()
