#!/bin/bash
# LaunchDaemon 清理重装 + 验证（确认能被 launchd 正常拉起）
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

echo "== plist 语法检查 =="
plutil -lint /Library/LaunchDaemons/com.voicecut.pf.plist
echo "== 卸载旧注册 =="
sudo -A launchctl bootout system/com.voicecut.pf 2>&1 || true
sleep 1
echo "== 重新 bootstrap =="
sudo -A launchctl bootstrap system /Library/LaunchDaemons/com.voicecut.pf.plist 2>&1 || true
sleep 2
echo "== 手动 kickstart（验证脚本能被 launchd 拉起） =="
sudo -A launchctl kickstart system/com.voicecut.pf 2>&1 || true
sleep 2
sudo -A launchctl print system/com.voicecut.pf 2>&1 | grep -E "state =|last exit code" | head -4
echo "== pf 状态 =="
sudo -A pfctl -si 2>&1 | grep -E "Status"
echo "== 系统日志里的报错（如有） =="
log show --last 2m --predicate 'eventMessage CONTAINS "voicecut"' 2>/dev/null | tail -5
echo "== FIX_DONE =="
