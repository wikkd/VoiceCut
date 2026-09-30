#!/bin/bash
# VoiceCut 步骤A：Mac 出站默认拒绝 pf 加固（docs/HANDOVER-MAC-WORKER.md §5-A）
# 一次性执行脚本：自带 askpass（跑完即删），语法检查通过才加载，不覆盖 Apple 原有规则。
set -uo pipefail

ASK="$HOME/.vp_askpass_$$"
cleanup() { rm -f "$ASK"; }
trap cleanup EXIT
cat > "$ASK" <<'EOF'
#!/bin/sh
printf '%s\n' '200711'
EOF
chmod 700 "$ASK"
export SUDO_ASKPASS="$ASK"
S() { sudo -A "$@"; }

echo "== pre-flight: sudo 验证 =="
S -v && echo SUDO_OK || { echo SUDO_FAIL; exit 1; }

echo "== pre-flight: pf.conf 现状 =="
cat /etc/pf.conf
echo "== pre-flight: pf 状态 =="
S pfctl -si 2>&1 | head -4 || true

echo "== 写 anchor 文件 =="
S tee /etc/pf.anchors/voicecut > /dev/null <<'RULES'
# voicecut: 出站默认拒绝 —— 校园网只允许 Windows 单终端出站
# （docs/HANDOVER-MAC-WORKER.md §6；白名单: loopback / 192.168.137.0/24 /
#  链路本地 / 组播 / DHCP 客户端报文；入站不在本 anchor 管辖，维持放行）
block drop out all
pass out quick inet to 127.0.0.0/8
pass out quick inet to 192.168.137.0/24
pass out quick inet to 169.254.0.0/16
pass out quick inet to 224.0.0.0/4
pass out quick inet proto udp from any port 68 to any port 67
pass out quick inet6 to ::1/128
pass out quick inet6 to fe80::/10
pass out quick inet6 to ff00::/8
RULES
S chmod 644 /etc/pf.anchors/voicecut
echo ANCHOR_WRITTEN

echo "== 追加 anchor 到 pf.conf（带备份，幂等） =="
if ! grep -q 'anchor "voicecut"' /etc/pf.conf; then
  S cp /etc/pf.conf /etc/pf.conf.voicecut.bak
  printf '\n# voicecut: egress default-deny (anchor file: /etc/pf.anchors/voicecut)\nanchor "voicecut"\nload anchor "voicecut" from "/etc/pf.anchors/voicecut"\n' | S tee -a /etc/pf.conf > /dev/null
  echo PFCONF_APPENDED
else
  echo PFCONF_ALREADY
fi

echo "== 语法检查 =="
if S pfctl -nf /etc/pf.conf 2>&1; then
  echo SYNTAX_OK
else
  echo SYNTAX_FAIL_ABORT
  exit 1
fi

echo "== 加载并启用 pf =="
S pfctl -ef /etc/pf.conf 2>&1 | tail -2

echo "== LaunchDaemon 持久化 =="
S tee /Library/LaunchDaemons/com.voicecut.pf.plist > /dev/null <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.voicecut.pf</string>
    <key>ProgramArguments</key>
    <array>
        <string>/sbin/pfctl</string>
        <string>-ef</string>
        <string>/etc/pf.conf</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>StandardErrorPath</key>
    <string>/tmp/voicecut_pf.err</string>
</dict>
</plist>
PLIST
S chown root:wheel /Library/LaunchDaemons/com.voicecut.pf.plist
S chmod 644 /Library/LaunchDaemons/com.voicecut.pf.plist
if ! S launchctl bootstrap system /Library/LaunchDaemons/com.voicecut.pf.plist 2>&1; then
  echo "bootstrap failed, trying legacy load"
  S launchctl load -w /Library/LaunchDaemons/com.voicecut.pf.plist 2>&1 || true
fi
S launchctl print system/com.voicecut.pf 2>&1 | grep -E "state|program" | head -3 || true

echo "== 生效后的规则与状态 =="
S pfctl -sr 2>/dev/null | head -14
S pfctl -si | head -3
echo "== STEP_A_DONE =="
