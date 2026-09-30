#!/bin/bash
# worker 开机自启守护（LaunchDaemon，以用户身份跑，KeepAlive 崩了自动拉起）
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
S -v || { echo SUDO_FAIL; exit 1; }

echo "== 停掉手工实例 =="
kill $(lsof -t -i :8766) 2>/dev/null || true
sleep 1

echo "== 安装 LaunchDaemon =="
S tee /Library/LaunchDaemons/com.voicecut.worker.plist > /dev/null <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.voicecut.worker</string>
    <key>UserName</key>
    <string>shuangyuexingxun</string>
    <key>ProgramArguments</key>
    <array>
        <string>/Users/shuangyuexingxun/vc-deploy/venv/bin/python</string>
        <string>-u</string>
        <string>worker_mac.py</string>
    </array>
    <key>WorkingDirectory</key>
    <string>/Users/shuangyuexingxun/vc-deploy/voicecut</string>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>StandardOutPath</key>
    <string>/Users/shuangyuexingxun/vc-deploy/worker.log</string>
    <key>StandardErrorPath</key>
    <string>/Users/shuangyuexingxun/vc-deploy/worker.log</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PYTHONUNBUFFERED</key>
        <string>1</string>
        <key>HF_HUB_OFFLINE</key>
        <string>1</string>
    </dict>
</dict>
</plist>
PLIST
S chown root:wheel /Library/LaunchDaemons/com.voicecut.worker.plist
S chmod 644 /Library/LaunchDaemons/com.voicecut.worker.plist

echo "== bootstrap =="
S launchctl bootout system/com.voicecut.worker 2>/dev/null || true
sleep 1
S launchctl bootstrap system /Library/LaunchDaemons/com.voicecut.worker.plist 2>&1 || true
sleep 20
S launchctl print system/com.voicecut.worker 2>&1 | grep -E "state =|last exit code|pid =" | head -4
echo "== 本机 health =="
curl -m 8 -s http://127.0.0.1:8766/health | head -c 150; echo
echo "== WORKER_DAEMON_DONE =="
