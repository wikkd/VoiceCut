"""开机看门狗：任务没跑完就守着；跑完且未到 8 点自动关机。

断电恢复链的最后一环（BIOS 来电自启是无条件的——断电时机器无法知道
任务状态，只能「开了再查」）：

1. 等 API 就绪（服务端启动恢复 + morning resume 都需要时间，先宽限）；
2. 盯 ``kind=train`` 的活动任务（idle_evolve 等其他 kind 不算）；
3. 连续 5 分钟无 train 任务（从开机算起）视为「没跑完的任务已清零」：
   - 未到 8 点 → 关机（60s 宽限，shutdown /a 可取消）；
   - 已过 8 点 → 保持开机（人在的一天，交给用户）。
4. API 持续失联 10 分钟也按「任务已死」走同一判定——服务崩了机器
   空转没有意义，任务状态在库里，下次开机自动续。

用法：scripts/win_boot_watchdog.py [--check | --once]
--check 决策照打印但不真关机；--once 只查一轮当前状态就退出。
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

sys.path.insert(0, str(Path(__file__).resolve().parent))
from win_morning_resume import BASE, api_ready, log  # noqa: E402

CUTOFF_HOUR = 8           # 过点不关：人在的一天
STABLE_EMPTY_MIN = 5      # 连续无 train 任务判定为「跑完了」
GRACE_S = 90              # 等 服务端resume + morning resume 提交
POLL_S = 30
API_DEAD_POLLS = 20       # 连续失联次数（≈10 分钟）按服务已死处理


def active_train_ids() -> list[str] | None:
    """活动 train 任务 id 列表；API 失联返回 None（与「空」区分开）。"""
    try:
        with urllib.request.urlopen(BASE + "/api/tasks/active", timeout=8) as r:
            act = json.loads(r.read())
    except Exception:
        return None
    return [t["id"] for t in act if t.get("kind") == "train"]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--check", action="store_true", help="决策照打印但不真关机")
    g.add_argument("--once", action="store_true", help="只查一轮当前状态")
    a = ap.parse_args()

    if a.once:
        ids = active_train_ids()
        line = f"[once] 活动 train 任务: {ids}"
        log(line)
        print(line)  # --once 是人工排查入口，stdout 也要看得见
        return
    if not api_ready():
        log("看门狗：API 未就绪，放弃（服务没起来）")
        return
    log(f"看门狗启动：守 train 任务；空稳 {STABLE_EMPTY_MIN} 分钟且 "
        f"<{CUTOFF_HOUR}:00 → 关机")

    time.sleep(GRACE_S)
    saw_work = False
    empty_since: float | None = None
    dead_polls = 0
    while True:
        ids = active_train_ids()
        if ids is None:
            dead_polls += 1
            if dead_polls >= API_DEAD_POLLS:
                log(f"API 连续失联 {dead_polls} 轮，按任务已死处理")
                ids = []
            else:
                time.sleep(POLL_S)
                continue
        dead_polls = 0

        if ids:
            if not saw_work:
                log(f"发现活动 train 任务（{len(ids)} 个）→ 守着")
            saw_work = True
            empty_since = None
        else:
            if empty_since is None:
                empty_since = time.time()
            waited = time.time() - empty_since
            if waited >= STABLE_EMPTY_MIN * 60:
                break
        time.sleep(POLL_S)

    before_cutoff = datetime.now().hour < CUTOFF_HOUR
    if before_cutoff:
        log("任务已完（或无事可做）且未到 8 点 → 60 秒后关机（取消：shutdown /a）")
        if not a.check:
            subprocess.run(["shutdown", "/s", "/t", "60", "/c",
                            "任务已完且未到8点，自动关机；取消请运行 shutdown /a"],
                           check=False)
    else:
        log("任务已完但已过 8 点 → 保持开机")


if __name__ == "__main__":
    main()
