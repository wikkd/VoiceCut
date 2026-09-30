#!/bin/bash
# pf 重做·第 1 步：应用防火墙放行 + 更新 anchor + 关闭态预载规则（不启用 pf）
# 全程看门狗在岗（/tmp/vc_pf_enabled + 心跳），SSH 一死 45s 内自动 pfctl -d。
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

echo "== 应用防火墙现状（事故嫌疑记录） =="
/usr/libexec/ApplicationFirewall/socketfilterfw --getglobalstate 2>&1
/usr/libexec/ApplicationFirewall/socketfilterfw --getblockall 2>&1
/usr/libexec/ApplicationFirewall/socketfilterfw --getstealthmode 2>&1

echo "== 放行 sshd 与 venv python（入站监听白名单） =="
for app in /usr/libexec/sshd-keygen-wrapper /usr/sbin/sshd \
           /Users/shuangyuexingxun/vc-deploy/venv/bin/python3 \
           /Users/shuangyuexingxun/vc-deploy/venv/bin/python3.12; do
  if [ -e "$app" ]; then
    /usr/libexec/ApplicationFirewall/socketfilterfw --add "$app" 2>&1 | tail -1
    /usr/libexec/ApplicationFirewall/socketfilterfw --unblockapp "$app" 2>&1 | tail -1
  fi
done
# 符号链接背后的真实二进制也放行（应用防火墙认签名路径）
REAL_PY=$(readlink -f /Users/shuangyuexingxun/vc-deploy/venv/bin/python3 2>/dev/null || true)
if [ -n "$REAL_PY" ] && [ -e "$REAL_PY" ]; then
  /usr/libexec/ApplicationFirewall/socketfilterfw --add "$REAL_PY" 2>&1 | tail -1
  /usr/libexec/ApplicationFirewall/socketfilterfw --unblockapp "$REAL_PY" 2>&1 | tail -1
fi

echo "== 更新 anchor（加 LAN 入站放行 22/8766） =="
S tee /etc/pf.anchors/voicecut > /dev/null <<'RULES'
# voicecut: 出站默认拒绝 —— 校园网只允许 Windows 单终端出站
# （docs/HANDOVER-MAC-WORKER.md §6；白名单: loopback / 192.168.137.0/24 /
#  链路本地 / 组播 / DHCP 客户端报文）
block drop out all
pass out quick inet to 127.0.0.0/8
pass out quick inet to 192.168.137.0/24
pass out quick inet to 169.254.0.0/16
pass out quick inet to 224.0.0.0/4
pass out quick inet proto udp from any port 68 to any port 67
pass out quick inet6 to ::1/128
pass out quick inet6 to fe80::/10
pass out quick inet6 to ff00::/8
# 入站：本 anchor 置于 com.apple/* 之后评估（last-match-wins + quick），
# 显式保住 LAN 内 SSH(22) 与 worker(8766)，其余入站维持系统原有行为。
pass in quick proto tcp from 192.168.137.0/24 to any port 22 keep state
pass in quick proto tcp from 192.168.137.0/24 to any port 8766 keep state
RULES
S chmod 644 /etc/pf.anchors/voicecut
echo ANCHOR_UPDATED

echo "== 语法检查 =="
if S pfctl -nf /etc/pf.conf 2>&1; then echo SYNTAX_OK; else echo SYNTAX_FAIL; exit 1; fi

echo "== 关闭态预载规则（pf 仍 Disabled） =="
S pfctl -f /etc/pf.conf 2>&1 | tail -1
S pfctl -si 2>&1 | grep Status
echo "== STEP1_DONE（pf 仍未启用） =="
