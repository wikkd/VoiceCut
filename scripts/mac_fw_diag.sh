#!/bin/bash
# 诊断：Windows→Mac:8766 被谁拦（应用防火墙 pf 锚点 vs 其他）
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

echo "== 1. 应用防火墙的 pf 锚点规则 =="
sudo -A pfctl -a "com.apple/250.ApplicationFirewall" -sr 2>&1 | head -10
echo "== 2. 8766 当前连接 =="
sudo -A lsof -nP -i :8766 2>/dev/null | head -6
echo "== 3. Mac 自连 LAN IP 8766（绕开外部发包方） =="
echo -n "LAN-IP self curl: "; curl -m 6 -s -o /dev/null -w "%{http_code}\n" http://192.168.137.243:8766/health || true
echo "== 4. 应用防火墙日志（最近 1 分钟拦截） =="
log show --last 1m --predicate 'eventMessage CONTAINS[c] "block" OR eventMessage CONTAINS[c] "8766"' --style compact 2>/dev/null | grep -viE "logd|lsass" | tail -6
echo "== DIAG_DONE =="
