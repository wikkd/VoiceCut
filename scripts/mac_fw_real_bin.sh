#!/bin/bash
# 精确放行真正监听端口的 Python 二进制（framework Python.app），并用 8766 实测验证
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

echo "== 找到真正运行的二进制路径 =="
BIN=$(ps -Ao comm | grep -m1 "MacOS/Python" || true)
[ -z "$BIN" ] && BIN=$(lsof -t -i :8766 | head -1 | xargs -I{} ps -p {} -o comm= 2>/dev/null)
echo "BIN=$BIN"
if [ -z "$BIN" ] || [ ! -e "$BIN" ]; then
  BIN="/opt/homebrew/Cellar/python@3.12/3.12.13_2/Frameworks/Python.framework/Versions/3.12/Resources/Python.app/Contents/MacOS/Python"
fi
[ -e "$BIN" ] || { echo BIN_MISSING; exit 1; }

echo "== 放行 $BIN =="
S "$FW" --add "$BIN" 2>&1
S "$FW" --unblockapp "$BIN" 2>&1

echo "== 白名单核对 =="
S "$FW" --listapps 2>/dev/null | grep -iA1 "MacOS/Python\|Python.app" | head -6

echo "== 用 http.server 实测（它正跑在 8766） =="
sleep 1
echo -n "LAN-IP 自连: "; curl -m 5 -s -o /dev/null -w "%{http_code}\n" http://192.168.137.243:8766/ || true
echo "== FW_REAL_FIX_DONE =="
