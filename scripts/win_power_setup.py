"""宿舍断电恢复链一键安装（Windows 侧）。

链路总览（2026-10-01 规则：夜间关机用户手动，不设自动关机任务）：
  1. BIOS「来电自启」——唯一手动步骤（断电状态下任何软件都无能为力；
     来电即开机，无法预判任务状态——「没任务就不开机」由开机看门狗等效：
     空稳 5 分钟且未到 8 点 → 自动关机）；
  2. Windows 自动登录——手动 netplwiz（密码不经过任何脚本）；
  3. 启动项——本脚本复制 VBS+vc_boot.cmd 到 Startup，登录后静默：
     熄屏（8 点前）→ VoiceCut 服务 → morning resume → 开机看门狗。

用法（管理员 PowerShell/cmd）：
    .venv\\Scripts\\python.exe scripts\\win_power_setup.py            # 安装/更新
    .venv\\Scripts\\python.exe scripts\\win_power_setup.py --status   # 查看状态
    .venv\\Scripts\\python.exe scripts\\win_power_setup.py --remove   # 全部移除

自动登录密码处理：本脚本**绝不**接收/存储密码。最稳的手工路径：
    Win+R → netplwiz → 点用户名 → 取消「要求用户输入用户名和密码」勾选 →
    输入一次密码。本脚本只做 AutoAdminLogon 状态检查。
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

PROJ = Path(__file__).resolve().parent.parent
STARTUP = Path(r"%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup")
STARTUP = Path(str(STARTUP).replace("%APPDATA%", str(Path.home() / "AppData" / "Roaming")))
VBS_SRC = PROJ / "scripts" / "vc_boot_hiddenrun.vbs"
VBS_DST = STARTUP / "vc_boot_hiddenrun.vbs"
TASK_NAME = "VoiceCut_GracefulShutdown"  # 已弃用：2026-10-01 起夜间关机用户手动
BOOT_CMD = f'wscript.exe //B "{VBS_SRC}"'


def _run(cmd: list[str]) -> tuple[int, str]:
    # 中文 Windows 的 schtasks 输出是 GBK——errors=replace 防解码炸线程
    r = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
    return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()


def schtasks_query() -> bool:
    code, _ = _run(["schtasks", "/Query", "/TN", TASK_NAME])
    return code == 0


def install_startup() -> None:
    STARTUP.mkdir(parents=True, exist_ok=True)
    # VBS 与 vc_boot.cmd 同目录解析：VBS 用自身目录拼 cmd 路径 → 复制一对
    import shutil
    shutil.copy2(VBS_SRC, VBS_DST)
    shutil.copy2(PROJ / "scripts" / "vc_boot.cmd", VBS_DST.with_name("vc_boot.cmd"))
    print(f"✓ 启动项已安装：{VBS_DST.name} + vc_boot.cmd（登录静默拉起服务+续跑+看门狗）")


def purge_shutdown_task() -> None:
    """2026-10-01 用户改规则：晚上自己关机，不要 22:50 自动关机。
    安装时顺带清掉历史遗留的计划任务（若有）。"""
    if schtasks_query():
        _run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"])
        print(f"✓ 已删除弃用的计划任务 {TASK_NAME}（夜间关机改用户手动）")


def check_autologon() -> None:
    """只检查并给出指引，绝不碰密码。"""
    import winreg
    val = 0
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon") as k:
            val, _ = winreg.QueryValueEx(k, "AutoAdminLogon")
    except OSError:
        pass
    if str(val) == "1":
        print("✓ 自动登录已开启")
    else:
        print("✗ 自动登录未开启 → 手动做一次：Win+R → netplwiz → 选中你的用户 → "
              "取消「要求用户输入用户名和密码」→ 确定（输入一次密码）")
        print("  （这是断电恢复链里除 BIOS 外唯一的手动步骤；密码不经过任何脚本）")


def status() -> None:
    if schtasks_query():
        print("计划任务 22:50 关机: ⚠ 仍存在（已弃用，重跑安装或 --remove 清掉）")
    else:
        print("计划任务 22:50 关机: ✓ 无（按新规则夜间关机由用户手动）")
    print(f"启动项 VBS: {'✓ 已安装' if VBS_DST.exists() else '✗ 未安装'}")
    check_autologon()
    print("BIOS 来电自启（只能手动确认）：开机进 BIOS → Advanced → APM → "
          "Restore AC Power Loss = Power On")
    print("晨间行为（开机看门狗，8 点闸门）：没跑完的任务自动续；"
          "空稳 5 分钟且未到 8 点 → 自动关机；过 8 点保持开机")


def remove() -> None:
    if schtasks_query():
        _run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"])
        print(f"✓ 已删除计划任务 {TASK_NAME}")
    for p in (VBS_DST, VBS_DST.with_name("vc_boot.cmd")):
        if p.exists():
            p.unlink()
            print(f"✓ 已删除 {p.name}")
    print("（自动登录与 BIOS 设置不动，需要的话自行还原）")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--status", action="store_true", help="只查看状态")
    g.add_argument("--remove", action="store_true", help="移除全部")
    a = ap.parse_args()

    if a.status:
        status()
        return
    if a.remove:
        remove()
        return
    is_admin = "S-1-5-32-544" in subprocess.run(
        ["whoami", "/groups"], capture_output=True, text=True).stdout
    if not is_admin:
        # 启动项复制不需要管理员；只有清理遗留计划任务才要。
        print("（非管理员：跳过遗留计划任务清理，其余照常）")
    else:
        purge_shutdown_task()
    install_startup()
    check_autologon()
    print("\n剩余手动步骤（各一次）：")
    print("  1. netplwiz 开自动登录（见上方指引）")
    print("  2. BIOS：Advanced → APM → Restore AC Power Loss = Power On")


if __name__ == "__main__":
    main()
