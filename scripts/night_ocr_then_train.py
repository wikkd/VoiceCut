"""一键夜间链：OCR 全量复核 → LLM 审查写回 → 触发训练管线。

编排（顺序执行，任一致命失败即停并留日志，不半盲继续）：
  1. 等 8765 API 就绪（开机场景服务还在拉起）；
  2. 无活动任务守卫（有任务在跑就不动，直接退出——绝不打断人工任务）；
  3. ocr_audit_all.py：有 preview 的素材逐段 OCR 复核（断点续跑）；
  4. llm_ocr_review.py：LLM 裁决 + 写回（fix/reasr 双通道）；
  5. POST /api/training/roles/<role>/pipeline 全阶段训练（quality/export/
     preprocess/train_s2/train_s1 全开）——素材已干净，直接开训。
角色与实验名写死「鹿目圆」（p-2228d82dc9 / char_f4180f57d6）。

用法（任务计划程序/手动均可）:
  .venv/Scripts/python.exe scripts/night_ocr_then_train.py [--skip-audit] [--dry-run]
日志: workdir/logs/night_ocr_then_train.log
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

PROJ = Path(__file__).resolve().parent.parent
BASE = "http://127.0.0.1:8765"
PID = "p-2228d82dc9"
ROLE = "char_f4180f57d6"
PY = PROJ / ".venv" / "Scripts" / "python.exe"
LOG = PROJ / "workdir" / "logs" / "night_ocr_then_train.log"


def log(msg: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass  # 日志被锁（另一实例持有）绝不能崩主链——stdout 仍在


def api_ready(timeout_s: float = 900) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(BASE + "/api/tasks/active", timeout=5) as r:
                r.read()
                return True
        except Exception:  # noqa: BLE001
            time.sleep(10)
    return False


def active_tasks() -> list:
    with urllib.request.urlopen(BASE + "/api/tasks/active", timeout=10) as r:
        return json.loads(r.read().decode())


def run_step(name: str, args: list[str], timeout_s: float = 7200) -> bool:
    """跑子脚本，stdout 追加到日志。OCR 全库可能 1-2 小时，超时按失败停链。"""
    log(f"[step] {name} 开始: {' '.join(args)}")
    proc = subprocess.run(
        [str(PY), *args], cwd=PROJ, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout_s)
    tail = (proc.stdout or "")[-3000:]
    if proc.returncode != 0:
        log(f"[step] {name} 失败 rc={proc.returncode}\n{tail}\n{proc.stderr[-1500:]}")
        return False
    log(f"[step] {name} 完成\n{tail}")
    return True


def start_training(dry: bool) -> dict | None:
    body = json.dumps({
        "project_id": PID,
        "exp_name": "鹿目圆-v2-clean",
        "quality": True, "export": True, "preprocess": True,
        "train_s2": True, "train_s1": True,
        # 训练档位：v2ProPlus batch≤8（旧坑）、epochs_s2 钉 20（过拟合规律 10~20 收手）
        "epochs_s1": 8, "epochs_s2": 20, "batch_s2": 8,
    }).encode()
    if dry:
        log(f"[dry-run] 训练请求体: {body.decode()}")
        return None
    req = urllib.request.Request(
        f"{BASE}/api/training/roles/{ROLE}/pipeline", data=body,
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        res = json.loads(r.read().decode())
    log(f"[train] 已提交: {res}")
    return res


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-audit", action="store_true", help="跳过 OCR/LLM，直接训练")
    ap.add_argument("--dry-run", action="store_true", help="只打印决策不提交训练")
    args = ap.parse_args()

    log(f"=== 夜间链启动 (skip_audit={args.skip_audit}, dry_run={args.dry_run}) ===")
    if not api_ready():
        log("API 15 分钟未就绪，中止（服务异常需人工介入）")
        sys.exit(1)
    log("API 就绪")

    tasks = active_tasks()
    if tasks:
        log(f"有活动任务 {len(tasks)} 个，守卫触发，全部中止（不抢跑）")
        sys.exit(2)
    log("无活动任务，守卫通过")

    if not args.skip_audit:
        if not run_step("ocr_audit_all", ["scripts/ocr_audit_all.py"], timeout_s=10800):
            log("OCR 复核失败，中止链（不带着脏数据训练）")
            sys.exit(3)
        if not run_step("llm_ocr_review", ["scripts/llm_ocr_review.py"], timeout_s=10800):
            log("LLM 审查失败，中止链")
            sys.exit(3)

    res = start_training(args.dry_run)
    log(f"=== 夜间链结束 {'(dry-run)' if args.dry else '训练已提交'} ===")


if __name__ == "__main__":
    main()
