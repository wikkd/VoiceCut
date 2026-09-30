#!/bin/bash
# 补挂 python3.12 framework 二进制的防火墙白名单（worker 实际运行的那个）+ 重启 worker + 全链路验证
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
FW=/usr/libexec/ApplicationFirewall/socketfilterfw

BIN312="/opt/homebrew/Cellar/python@3.12/3.12.13_2/Frameworks/Python.framework/Versions/3.12/Resources/Python.app/Contents/MacOS/Python"
if [ -e "$BIN312" ]; then
  S "$FW" --add "$BIN312" 2>&1 | tail -1
  S "$FW" --unblockapp "$BIN312" 2>&1 | tail -1
fi
echo "== 白名单（python 相关全部列出） =="
S "$FW" --listapps 2>/dev/null | grep -iB1 "python" | grep -E "^[0-9]+ :" | head -6

echo "== 重启 worker（kill http.server + 起真 worker） =="
kill $(lsof -t -i :8766) 2>/dev/null
sleep 1
cd ~/vc-deploy/voicecut
PYTHONUNBUFFERED=1 nohup ~/vc-deploy/venv/bin/python worker_mac.py > ~/vc-deploy/worker.log 2>&1 &
echo WORKER_LAUNCHED
sleep 30
echo "== Mac 本机 health =="
curl -m 8 -s http://127.0.0.1:8766/health | head -c 220; echo
tail -2 ~/vc-deploy/worker.log
echo "== RESTART_DONE =="
