#!/bin/bash
# pf 重做·第 2 步：启用 pf（规则已于关闭态预载）+ Mac 本地快速自检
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

echo "== 启用 pf =="
S pfctl -e 2>&1 | tail -1
echo "== 状态 =="
S pfctl -si 2>&1 | grep -E "Status"
echo "== 规则尾部（应含 voicecut 的 pass in） =="
S pfctl -sr 2>/dev/null | tail -4
echo "== Mac 本地自检 =="
echo -n "baidu(应失败): "; curl -m 4 -s -o /dev/null -w "%{http_code}\n" http://www.baidu.com || true
timeout 6 bash -c 'echo > /dev/tcp/192.168.137.1/8765' 2>&1 | head -1
echo "lan8765_exit=$?  (refused=LAN 出站通；timeout=出站被拦)"
echo "== STEP2_DONE =="
