#!/bin/bash
# pf 状态检查（只读，不动任何东西）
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

echo "== pf 状态 =="
SUDO_ASKPASS="$ASK" sudo -A pfctl -si 2>&1 | grep -E "Status"
echo "== 残留 pfctl 进程 =="
ps aux | grep -E "pfctl" | grep -v grep || echo "none"
echo "== 心跳与窗口标记 =="
ls -la /tmp/vc_pf_heartbeat /tmp/vc_pf_enabled 2>&1 | awk '{print $NF, $6, $7, $8}'
date "+now: %F %T"
echo "== CHECK_DONE =="
