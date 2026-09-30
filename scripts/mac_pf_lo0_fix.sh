#!/bin/bash
# 修复 pf 对 loopback 的误伤：加 set skip on lo0 + 重载（内置自我看门狗）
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

echo "== 确认 lo0 被拦：临时监听 18888 + loopback curl =="
( ~/vc-deploy/venv/bin/python -m http.server 18888 --bind 127.0.0.1 >/dev/null 2>&1 & echo $! > /tmp/vc_http.pid ) 
sleep 2
echo -n "修复前 loopback: "; curl -m 4 -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:18888/ || true
kill $(cat /tmp/vc_http.pid) 2>/dev/null

echo "== 加 set skip on lo0（幂等） =="
if ! grep -q "set skip on lo0" /etc/pf.conf; then
  S cp /etc/pf.conf /etc/pf.conf.lo0.bak
  printf 'set skip on lo0\n' | S tee -a /etc/pf.conf > /dev/null
  echo LO0_APPENDED
else
  echo LO0_ALREADY
fi
S pfctl -nf /etc/pf.conf 2>&1 | grep -v "could result\|present in the main\|See /etc" || true
echo "== 重载 =="
S pfctl -f /etc/pf.conf 2>&1 | tail -1
S pfctl -si 2>&1 | grep Status
echo "== 修复后 loopback 复测 =="
( ~/vc-deploy/venv/bin/python -m http.server 18888 --bind 127.0.0.1 >/dev/null 2>&1 & echo $! > /tmp/vc_http.pid )
sleep 2
echo -n "修复后 loopback: "; curl -m 4 -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:18888/ || true
kill $(cat /tmp/vc_http.pid) 2>/dev/null
echo "== worker 8766 复测（Mac 本机） =="
echo -n "worker: "; curl -m 25 -s http://127.0.0.1:8766/health | head -c 260; echo
echo "== LO0_FIX_DONE =="
