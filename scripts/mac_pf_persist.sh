#!/bin/bash
# pf 收尾：anchor 内容验证 + 开机持久化（拆分 -f/-e，避开 -ef 组合的坑）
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

echo "== anchor 内部规则 =="
sudo -A pfctl -a voicecut -sr 2>&1
echo "== 安装开机脚本 =="
sudo -A tee /Library/Scripts/voicecut_pf_boot.sh > /dev/null <<'BOOT'
#!/bin/bash
# 开机恢复 voicecut pf 规则：先载规则再启用（分步，避免 -ef 组合卡死）
/sbin/pfctl -f /etc/pf.conf 2>/dev/null
/sbin/pfctl -e 2>/dev/null
exit 0
BOOT
sudo -A chown root:wheel /Library/Scripts/voicecut_pf_boot.sh
sudo -A chmod 700 /Library/Scripts/voicecut_pf_boot.sh
echo BOOT_SCRIPT_INSTALLED

echo "== 安装 LaunchDaemon =="
sudo -A tee /Library/LaunchDaemons/com.voicecut.pf.plist > /dev/null <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.voicecut.pf</string>
    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>/Library/Scripts/voicecut_pf_boot.sh</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>StandardErrorPath</key>
    <string>/tmp/voicecut_pf.err</string>
</dict>
</plist>
PLIST
sudo -A chown root:wheel /Library/LaunchDaemons/com.voicecut.pf.plist
sudo -A chmod 644 /Library/LaunchDaemons/com.voicecut.pf.plist

echo "== bootstrap（RunAtLoad 会立即重放 -f/-e，应无害） =="
if ! sudo -A launchctl bootstrap system /Library/LaunchDaemons/com.voicecut.pf.plist 2>&1; then
  echo "bootstrap 失败，尝试 legacy load"
  sudo -A launchctl load -w /Library/LaunchDaemons/com.voicecut.pf.plist 2>&1 || true
fi
sleep 2
sudo -A launchctl print system/com.voicecut.pf 2>&1 | grep -E "state|last exit" | head -3
echo "== 重放后 pf 状态 =="
sudo -A pfctl -si 2>&1 | grep -E "Status"
echo "== anchor 内部规则（重放后） =="
sudo -A pfctl -a voicecut -sr 2>&1 | head -12
echo "== PERSIST_DONE =="
