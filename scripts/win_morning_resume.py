"""宿舍断电 morning resume：来电开机后接管 A/B 编排脚本的续跑。

链路：BIOS 来电自启 → Windows 自动登录 → 启动项 vbs 静默拉起本脚本（与
VoiceCut 服务一起）。服务自己的 ``app/web/resume.py`` 会恢复**服务端**任务
（训练管线等）；但 ``scripts/ab_ryoko_run.py`` 是客户端轮询编排，断电即死、
没人替它提交 B 版——本脚本补的就是这一环：

1. 等 8765 API 就绪（最多 15 分钟）；
2. 查 training_runs：鹿目圆-ab-full / 鹿目圆-ab-noRyoko 都有 best → 实验已
   完成，直接退出（自灭，之后每次开机都是空转，启动项留着无害）；
3. 没跑完且没有别的 ab_ryoko_run.py 在跑 → 后台重启它（幂等：已完成的
   版本自动跳过；它自己的 ensure_idle 会等 GPU 空闲再提交）。

用法：.venv/Scripts/python.exe scripts/win_morning_resume.py [--check]
--check 只打印决策不实际拉起（手动验证用，安全：绝不碰运行中的任务）。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

PROJ = Path(__file__).resolve().parent.parent
BASE = "http://127.0.0.1:8765"
AB_EXPS = ("鹿目圆-ab-full", "鹿目圆-ab-noRyoko")
LOG = PROJ / "workdir" / "logs" / "win_morning_resume.log"


def log(msg: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")


def api_ready(timeout_s: float = 900) -> bool:
    """等服务起来：BIOS→登录→flask 启动通常 2~3 分钟，放宽到 15 分钟。"""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(BASE + "/api/tasks/active", timeout=5) as r:
                r.read()
                return True
        except Exception:
            time.sleep(5)
    return False


def best_recorded(exp: str) -> bool:
    con = sqlite3.connect(str(PROJ / "workdir" / "voicecut.db"))
    try:
        n = con.execute("SELECT COUNT(*) FROM training_runs WHERE exp=?",
                        (f"{exp}-best",)).fetchone()[0]
    finally:
        con.close()
    return n > 0


def ab_running() -> bool:
    """已有 ab_ryoko_run.py 在跑就绝不双开（双开会竞态重复提交训练）。"""
    ps = ["powershell", "-NoProfile", "-Command",
          "(Get-CimInstance Win32_Process -Filter \"Name like 'python%'\" | "
          "Where-Object { $_.CommandLine -match 'ab_ryoko_run' }).Count"]
    try:
        out = subprocess.run(ps, capture_output=True, text=True, timeout=30).stdout
        return int(out.strip() or 0) > 0
    except Exception:
        return True  # 查不清就当在跑，宁可少跑不双开


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true",
                    help="只打印决策，不实际拉起（验证用）")
    a = ap.parse_args()

    if not api_ready():
        log("8765 十五分钟内没就绪，放弃（服务可能没被拉起，查启动项/服务日志）")
        return
    log(f"API 就绪 base={BASE}")

    done = [e for e in AB_EXPS if best_recorded(e)]
    missing = sorted(set(AB_EXPS) - set(done))
    if not missing:
        log("A/B 实验已全部完成 → morning resume 自灭")
        return
    if ab_running():
        log("ab_ryoko_run.py 已在运行，不双开")
        return
    if a.check:
        log(f"[check] 决策：将拉起 ab_ryoko_run.py 续跑缺失版 {missing}")
        return

    stamp = f"{datetime.now():%Y%m%d_%H%M%S}"
    out_path = PROJ / "workdir" / "logs" / f"ab_ryoko_resume_{stamp}.log"
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    with open(out_path, "wb") as out:
        subprocess.Popen(
            [str(PROJ / ".venv" / "Scripts" / "python.exe"),
             str(PROJ / "scripts" / "ab_ryoko_run.py")],
            cwd=str(PROJ), stdout=out, stderr=subprocess.STDOUT, env=env,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP
            | subprocess.DETACHED_PROCESS, close_fds=True)
    log(f"已拉起 ab_ryoko_run.py（续跑 {missing}），输出 {out_path.name}")


if __name__ == "__main__":
    sys.exit(main())
