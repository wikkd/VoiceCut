#!/bin/bash
# pf 启用后的完整验证（只读）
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

echo "== 1. pf 状态 =="
sudo -A pfctl -si 2>&1 | grep -E "Status"
echo "== 2. voicecut 规则是否生效 =="
sudo -A pfctl -sr 2>/dev/null | grep -cE "block drop out|port 8766|port 22" && echo RULES_PRESENT
sudo -A pfctl -sr 2>/dev/null | tail -3
echo "== 3. 出站到外网（应 000 失败） =="
echo -n "baidu: "; curl -m 5 -s -o /dev/null -w "%{http_code}\n" http://www.baidu.com || echo "curl_exit=$?"
echo "== 4. LAN 出站 192.168.137.1:8765（应瞬间 refused = 通） =="
S=$(date +%s)
bash -c 'echo > /dev/tcp/192.168.137.1/8765' 2>/dev/null; RC=$?
E=$(date +%s)
echo "rc=$RC, elapsed=$((E-S))s (rc!=0 且秒级 = LAN 出站通，到达了对端)"
echo "== 5. DNS 黑洞仍生效 =="
grep nameserver /etc/resolv.conf
echo "== VERIFY_DONE =="
