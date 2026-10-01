# 宿舍断电恢复链(23:00 断电 → 6 点来电 → 6:30 前自动续跑)

> 安装:`.venv/Scripts/python.exe scripts/win_power_setup.py`(管理员,一次)
> 状态:`--status` / 移除:`--remove`

## 链路

```
22:50  计划任务 VoiceCut_GracefulShutdown → shutdown /s /t 120
       （提前于 23:00 硬断电,给数据库/任务状态干净落盘的机会;
         人在场不想关: shutdown /a 取消）
23:00  宿舍断电,机器已是关机状态
 6:00  来电 → BIOS「来电自启」直接开机     ← 唯一手动设置,见下
 6:0x  Windows 自动登录                     ← netplwiz,一次,密码不经过脚本
 6:0x  启动项 vc_boot_hiddenrun.vbs → vc_boot.cmd:
         1. 8765 未监听才启动 VoiceCut(--no-reload --no-browser)
         2. 拉起 scripts/win_morning_resume.py(后台)
 6:0x  morning resume:
         - 等 API 就绪(最多 15 分钟)
         - 查 training_runs:A/B 两版都有 best → 退出(自灭)
         - 未跑完且 ab_ryoko_run.py 没在跑 → 后台重启它(幂等,自动续)
 6:30  训练已在跑
```

服务端自带恢复(`app/web/resume.py`):启动时把 interrupted 的训练任务按
resume 载荷重新提交——与 morning resume 双保险,互不冲突(恢复链把旧行
转 cancelled,morning resume 只看 training_runs 的 best 记录兜底客户端编排)。

## 唯二手动步骤(各一次)

1. **BIOS 来电自启**(断电状态下任何软件都无能为力):
   开机按 Del 进 BIOS → `Advanced` → `APM` →
   `Restore AC Power Loss` = **Power On** → F10 保存。
   (ASUS PRIME B650M-R;若选项叫 ErP,注意 ErP Enabled 会禁用来电自启,
   保持 ErP Disabled。)

2. **Windows 自动登录**:
   `Win+R` → `netplwiz` → 选中用户 → 取消「要求用户输入用户名和密码」→
   确定(输入一次密码)。密码只进 LSA,不经过任何脚本/文件。

## 文件

| 文件 | 作用 |
|---|---|
| `scripts/win_power_setup.py` | 一键安装/状态/移除(计划任务+启动项) |
| `scripts/vc_boot.cmd` | 开机引导:端口守卫拉服务 + morning resume |
| `scripts/vc_boot_hiddenrun.vbs` | 静默启动包装(无黑窗) |
| `scripts/win_morning_resume.py` | A/B 编排续跑(--check 干跑验证) |
| 计划任务 `VoiceCut_GracefulShutdown` | 每日 22:50 优雅关机 |

## 已知取舍

- 22:50 关机是每日的:不断电的晚上也会关。人在场:`shutdown /a` 取消;
  长期需要通宵: `schtasks /Change /TN VoiceCut_GracefulShutdown /DISABLE`。
- 断电窗口内(23:00-6:00)Mac worker 也不可用(同一路由器断电),训练
  必然中断——这正是优雅关机存在的意义:把中断点变成可恢复的状态。
- 训练中间态靠 GPT-SoVITS 每 5 epoch 的断点 + 数据指纹缓存:重提后已完成
  的导出/预处理/训练段按指纹直接跳过。
