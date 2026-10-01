# 宿舍断电恢复链(23:00 断电 → 6 点来电 → 自动续跑/自动关机)

> 规则(2026-10-01 用户定稿):**夜间关机由用户手动**,不设自动关机任务;
> 晨间开机看门狗:没跑完的任务自动续;空稳 5 分钟且未到 8 点 → 自动关机;
> 过 8 点保持开机。开机时 8 点前自动熄屏。

## 链路

```
23:00  宿舍断电(用户已手动关机,或任务中断由恢复链兜底)
 6:00  来电 → BIOS「来电自启」直接开机     ← 唯一手动设置,见下
 6:0x  Windows 自动登录                     ← netplwiz,一次,密码不经过脚本
 6:0x  启动项 vc_boot_hiddenrun.vbs → vc_boot.cmd:
         0. 8 点前自动熄屏(win_screen_off.ps1)
         1. 8765 未监听才启动 VoiceCut(--no-reload --no-browser)
         2. win_morning_resume.py:A/B 实验没跑完 → 幂等续跑 ab_ryoko_run
         3. win_boot_watchdog.py:守 kind=train 的活动任务
 6:0x+ 有任务 → 守着跑;空稳 5 分钟:
         - 未到 8 点 → shutdown /s /t 60(shutdown /a 可取消)
         - 过 8 点  → 保持开机
```

「只有任务没跑完才开机」的等效实现:BIOS 来电自启是无条件的(断电时
机器无法读任务状态),空开的情况由看门狗在几分钟内自己关掉——一次
1~2 分钟的空开机是这个方案的最小代价。

服务端自带恢复(`app/web/resume.py`):启动时把 interrupted 的训练任务按
resume 载荷重新提交——与 morning resume 双保险,互不冲突。

## 唯二手动步骤(各一次)

1. **BIOS 来电自启**(断电状态下任何软件都无能为力):
   开机按 Del 进 BIOS → `Advanced` → `APM` →
   `Restore AC Power Loss` = **Power On** → F10 保存。
   (ASUS PRIME B650M-R;ErP 保持 Disabled,否则来电自启失效。)

2. **Windows 自动登录**:
   `Win+R` → `netplwiz` → 选中用户 → 取消「要求用户输入用户名和密码」→
   确定(输入一次密码)。密码只进 LSA,不经过任何脚本/文件。

## 文件

| 文件 | 作用 |
|---|---|
| `scripts/win_power_setup.py` | 一键安装/状态/移除(启动项;清理弃用的关机任务) |
| `scripts/vc_boot.cmd` | 开机引导:熄屏 → 端口守卫拉服务 → 续跑 → 看门狗 |
| `scripts/vc_boot_hiddenrun.vbs` | 静默启动包装(无黑窗) |
| `scripts/win_morning_resume.py` | A/B 编排续跑(--check 干跑验证) |
| `scripts/win_boot_watchdog.py` | 任务看门狗(--once 单查 / --check 干跑) |
| `scripts/win_screen_off.ps1` | 8 点前熄屏(SC_MONITORPOWER) |

## 已知取舍

- 晨间「空开」:来电时即使没任务,机器也会开 5~10 分钟自查后再关——
  BIOS 层面无法预判任务状态,这是全自动的最小代价。
- 看门狗只认 `kind=train`:idle_evolve 等其他任务不挡关机。
- 8 点闸门是硬编码(`win_boot_watchdog.py` CUTOFF_HOUR / `win_screen_off.ps1`),
  改作息改这两处。
- 训练中间态靠 GPT-SoVITS 每 5 epoch 的断点 + 数据指纹缓存:重提后已完成
  的导出/预处理/训练段按指纹直接跳过(S2 断点续训秒过)。
- 手动夜间关机时若有任务在跑:任务被中断,下次开机自动续——和硬断电
  一样的恢复路径,只是更干净。
