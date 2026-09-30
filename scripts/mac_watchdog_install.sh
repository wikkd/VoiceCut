#!/bin/bash
# 在 Mac 上安装 pf 自救看门狗（root LaunchDaemon）。一次性安装脚本，自带 askpass 自清理。
set -uo pipefail

ASK=/tmp/vp_ask_$$
cleanup() { rm -f "$ASK"; }
trap cleanup EXIT
cat > "$ASK" <<'EOF'
#!/bin/sh
printf '%s\n' '200711'
EOF
chmod 700 "$ASK"
export SUDO_ASKPASS="$ASK"
S() { sudo -A "$@"; }

echo "== sudo 验证 =="
S -v && echo SUDO_OK || { echo SUDO_FAIL; exit 1; }

echo "== 安装看门狗脚本 =="
S tee /Library/Scripts/voicecut_watchdog.sh > /dev/null <<'WD'
#!/bin/bash
# VoiceCut pf 自救看门狗（root LaunchDaemon，每 20s 执行一次）
# 触发条件（三者同时满足才动手）：
#   /tmp/vc_pf_enabled    —— pf 工作窗口标记（开始 pf 操作时创建，验证通过后手动删除）
#   /tmp/vc_pf_heartbeat  —— Windows 侧心跳文件（约 12s/跳）；缺失或 45s 未更新 = SSH 已死
#   pf 实际处于 Enabled
# 动作：/sbin/pfctl -d + 日志；随后清除窗口标记（不重复触发）。
# 另有 DRYRUN 模式：存在 /tmp/vc_watchdog_test 时只写心跳日志，证明调度在跑。
LOG=/tmp/vc_pf_rescue.log
HB=/tmp/vc_pf_heartbeat
MARKER=/tmp/vc_pf_enabled

if [ -f /tmp/vc_watchdog_test ]; then
  echo "$(date '+%F %T') dryrun tick (launchd alive)" >> "$LOG"
  exit 0
fi

[ -f "$MARKER" ] || exit 0

now=$(date +%s)
hbm=$(stat -f %m "$HB" 2>/dev/null || echo 0)
age=$((now - hbm))
[ "$age" -lt 45 ] && exit 0

if ! /sbin/pfctl -si 2>/dev/null | grep -q "Status: Enabled"; then
  rm -f "$MARKER"   # pf 已不在启用态：工作窗口结束，自动撤防
  exit 0
fi

/sbin/pfctl -d 2>/dev/null
echo "$(date '+%F %T') HEARTBEAT STALE (${age}s) -> pfctl -d executed (self-rescue)" >> "$LOG"
rm -f "$MARKER"
WD
S chown root:wheel /Library/Scripts/voicecut_watchdog.sh
S chmod 700 /Library/Scripts/voicecut_watchdog.sh
echo WATCHDOG_SCRIPT_INSTALLED

echo "== 安装 LaunchDaemon =="
S tee /Library/LaunchDaemons/com.voicecut.watchdog.plist > /dev/null <<'PL'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.voicecut.watchdog</string>
    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>/Library/Scripts/voicecut_watchdog.sh</string>
    </array>
    <key>StartInterval</key>
    <integer>20</integer>
    <key>RunAtLoad</key>
    <true/>
    <key>StandardErrorPath</key>
    <string>/tmp/vc_watchdog.err</string>
</dict>
</plist>
PL
S chown root:wheel /Library/LaunchDaemons/com.voicecut.watchdog.plist
S chmod 644 /Library/LaunchDaemons/com.voicecut.watchdog.plist

echo "== 加载守护进程 =="
if ! S launchctl bootstrap system /Library/LaunchDaemons/com.voicecut.watchdog.plist 2>&1; then
  echo "bootstrap 失败，尝试 legacy load"
  S launchctl load -w /Library/LaunchDaemons/com.voicecut.watchdog.plist 2>&1 || true
fi
S launchctl print system/com.voicecut.watchdog 2>&1 | grep -E "state|run interval" | head -3
echo "== 当前 pf 状态（应为 Disabled） =="
S pfctl -si 2>&1 | head -2
echo "== INSTALL_DONE =="
