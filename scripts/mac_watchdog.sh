#!/bin/bash
# VoiceCut pf 自救看门狗（root LaunchDaemon，每 20s 执行一次）
# 触发条件（三者同时满足才动手）：
#   /tmp/vc_pf_enabled    —— pf 工作窗口标记（开始 pf 操作时创建，验证通过后手动删除）
#   /tmp/vc_pf_heartbeat  —— Windows 侧心跳文件（约 12s/跳）；缺失或 45s 未更新 = SSH 已死
#   pf 实际处于 Enabled
# 动作：/sbin/pfctl -d + 日志；随后清除窗口标记（不重复触发）。
# 另有 DRYRUN 模式：存在 /tmp/vc_watchdog_test 时只写心跳日志，证明调度在跑。
LOG=/tmp/vc_pf_rescue.log
HB=/tmp/vc_pf_heartbeat
MARKER=/tmp/vc_pf_enabled

if [ -f /tmp/vc_watchdog_test ]; then
  echo "$(date '+%F %T') dryrun tick (launchd alive)" >> "$LOG"
  exit 0
fi

[ -f "$MARKER" ] || exit 0

now=$(date +%s)
hbm=$(stat -f %m "$HB" 2>/dev/null || echo 0)
age=$((now - hbm))
[ "$age" -lt 45 ] && exit 0

if ! /sbin/pfctl -si 2>/dev/null | grep -q "Status: Enabled"; then
  rm -f "$MARKER"   # pf 已不在启用态：工作窗口结束，自动撤防
  exit 0
fi

/sbin/pfctl -d 2>/dev/null
echo "$(date '+%F %T') HEARTBEAT STALE (${age}s) -> pfctl -d executed (self-rescue)" >> "$LOG"
rm -f "$MARKER"
