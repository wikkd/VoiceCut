# Win32 唤醒定时 + 任务计划安装：明早 06:30 从睡眠/休眠唤醒并跑夜间链。
#
# 唤醒机制：schtasks 任务带 /v1 /Z（唤醒运行）+ 电源策略 ALLOWWAKE。BIOS RTC
# 唤醒跨厂商标识不一（有的叫 RTC Alarm），schtasks 的 wake-to-run 是最稳的软
# 唤醒路径：睡眠/休眠均有效；**关机（S5）不保证**——关机场景仍依赖 vc_boot.cmd
# 的断电恢复链（BIOS 来电自启 + 启动项）。
#
# 链路：06:30 schtasks 唤醒 → Windows 自动登录（netplwiz 已配）→ 本任务直接跑
# night_ocr_then_train.py（不走 Startup 的 vc_boot，避免重复拉起服务——服务由
# vc_boot 拉起？不：唤醒到登录桌面时 Startup 也会跑 vc_boot.cmd，它会幂等拉起
# 服务与看门狗；本任务只负责夜间链脚本）。熄屏由 vc_boot.cmd 第 0 步完成（8 点
# 前 SendMessage 熄屏），鼠标键盘一动即亮（硬件行为，无需脚本）。
#
# 用法（普通权限即可，创建自己的任务不需要管理员）：
#   .venv/Scripts/python.exe scripts/win_wake_0630_setup.py            # 安装明早 06:30
#   .venv/Scripts/python.exe scripts/win_wake_0630_setup.py --status   # 查询
#   .venv/Scripts/python.exe scripts/win_wake_0630_setup.py --remove   # 移除
# ASCII only（schtasks + PS5.1 GBK 兼容）。
from __future__ import annotations

import argparse
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

PROJ = Path(__file__).resolve().parent.parent
PY = PROJ / ".venv" / "Scripts" / "python.exe"
LOG = PROJ / "workdir" / "logs"
TASK_NAME = "VoiceCut_Wake_0630"
WAKE_TIME = "06:30"


def _run(cmd: list[str]) -> tuple[int, str]:
    r = subprocess.run(cmd, capture_output=True)
    return r.returncode, (r.stdout or b"").decode("gbk", errors="replace") + \
        (r.stderr or b"").decode("gbk", errors="replace")


def install() -> None:
    LOG.mkdir(parents=True, exist_ok=True)
    bat = PROJ / "scripts" / "vc_wake_run.cmd"
    bat.write_text(
        "@echo off\r\n"
        "rem 06:30 wake-to-run: night chain (OCR audit -> LLM review -> training)\r\n"
        f"\"{PY}\" \"{PROJ / 'scripts' / 'night_ocr_then_train.py'}\""
        f" >> \"{LOG / 'night_ocr_then_train.log'}\" 2>&1\r\n",
        encoding="ascii", errors="ignore")
    # schtasks /V1 需要密码校验（实测报「用户帐户限制」）——用 PowerShell
    # Register-ScheduledTask（InteractiveToken 免密码）+ WakeToRun。
    ps = (
        "$action  = New-ScheduledTaskAction -Execute "
        f"'{bat}'\n"
        "$trigger = New-ScheduledTaskTrigger -Once -At "
        "(Get-Date).Date.AddDays(1).AddHours(6).AddMinutes(30)\n"
        "$settings = New-ScheduledTaskSettingsSet -WakeToRun -StartWhenAvailable "
        "-ExecutionTimeLimit (New-TimeSpan -Hours 12)\n"
        "Register-ScheduledTask -TaskName 'VoiceCut_Wake_0630' -Action $action "
        "-Trigger $trigger -Settings $settings -Force | Out-String")
    rc, out = _run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                    "-Command", ps])
    print(out)
    if rc != 0 or "Ready" not in out:
        sys.exit(1)
    rc2, out2 = _run(["powercfg", "/query", "SCHEME_CURRENT", "SUB_SLEEP", "ALLOWWAKE"])
    print(f"powercfg ALLOWWAKE rc={rc2}: {'已启用' if '0x1' in out2 else '（若唤醒失败请手动开启「允许唤醒定时器」）'}")
    print("已安装: VoiceCut_Wake_0630 @ 明天 06:30 (WakeToRun, InteractiveToken)")


def status() -> None:
    rc, out = _run(["schtasks", "/Query", "/TN", TASK_NAME, "/V", "/FO", "LIST"])
    print(out if rc == 0 else f"任务不存在（rc={rc}）")


def remove() -> None:
    rc, out = _run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"])
    print(out if rc == 0 else f"删除失败 rc={rc}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--remove", action="store_true")
    a = ap.parse_args()
    if a.status:
        status()
    elif a.remove:
        remove()
    else:
        install()
