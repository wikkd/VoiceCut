#!/bin/bash
# worker 部署·前置：应用防火墙放行 venv python（入站 :8766 需要它）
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
echo "== 放行 venv python（符号链接 + 真实二进制） =="
for app in /Users/shuangyuexingxun/vc-deploy/venv/bin/python3 \
           /Users/shuangyuexingxun/vc-deploy/venv/bin/python3.12; do
  if [ -e "$app" ]; then
    S "$FW" --add "$app" 2>&1 | tail -1
    S "$FW" --unblockapp "$app" 2>&1 | tail -1
  fi
done
REAL_PY=$(readlink -f /Users/shuangyuexingxun/vc-deploy/venv/bin/python3 2>/dev/null || true)
if [ -n "$REAL_PY" ] && [ -e "$REAL_PY" ]; then
  S "$FW" --add "$REAL_PY" 2>&1 | tail -1
  S "$FW" --unblockapp "$REAL_PY" 2>&1 | tail -1
fi
echo "== 白名单核对（应含 python） =="
S "$FW" --listapps 2>/dev/null | grep -iB1 "python" | head -8
echo "== sshd 白名单补挂（第一轮 --add 未加 sudo 未生效） =="
for app in /usr/libexec/sshd-keygen-wrapper /usr/sbin/sshd; do
  if [ -e "$app" ]; then
    S "$FW" --add "$app" 2>&1 | tail -1
    S "$FW" --unblockapp "$app" 2>&1 | tail -1
  fi
done
echo "== FW_ALLOW_DONE =="
