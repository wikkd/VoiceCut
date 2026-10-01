@echo off
rem vc-boot: 开机自启 VoiceCut（宿舍断电恢复链一环）
rem 链路：BIOS 来电自启 → Windows 自动登录 → 本启动项 → 熄屏/服务/续跑/看门狗
rem 静默运行：本 cmd 由 hiddenrun.vbs 拉起，无窗口。
rem 重复开机无害：服务被 8765 占用检测挡住；morning resume/看门狗幂等。
rem 注意：三个长活进程都用 start /B——本 cmd 自身跑完即退，控制台由
rem 存活中的子进程托住（console 在最后一个附着进程退出前不销毁）。

setlocal
chcp 65001 >nul
set "PROJ=C:\Users\FrostStarInquire\Desktop\VoiceCut"
set "PY=%PROJ%\.venv\Scripts\python.exe"
set "LOGDIR=%PROJ%\workdir\logs"
rem ffmpeg（S2 训练逐条解码用）只在 D:\ffmpeg，注册表 PATH 没有它——
rem 2026-10-01 教训：开机自启的服务没 ffmpeg → S2 全样本加载失败。
set "PATH=D:\ffmpeg;%PATH%"

if not exist "%LOGDIR%" mkdir "%LOGDIR%"

rem 0) 8 点前开机自动熄屏（晨间自动开机不亮灯；白天手动开机不受影响）
powershell -NoProfile -ExecutionPolicy Bypass -File "%PROJ%\scripts\win_screen_off.ps1" >> "%LOGDIR%\vc_boot.log" 2>&1

rem 1) VoiceCut 服务（8765）：已被占用说明服务已在跑（或别的实例），跳过
rem    --no-reload 必须：reloader 会派子进程，断电恢复场景下多一层进程树
rem    就多一分不干净退出的风险。
netstat -ano | findstr /R ":8765 .*LISTENING" >nul 2>&1
if errorlevel 1 (
  start "" /B "%PY%" "%PROJ%\voicecut.py" --no-reload --no-browser >> "%PROJ%\workdir\server_stdout.log" 2>&1
)

rem 2) morning resume：等 API 就绪后检查 A/B 实验是否需要续跑（幂等、自灭）
start "" /B "%PY%" "%PROJ%\scripts\win_morning_resume.py" >> "%LOGDIR%\win_morning_resume.log" 2>&1

rem 3) 开机看门狗：守 train 任务；空稳 5 分钟且 <8:00 自动关机
start "" /B "%PY%" "%PROJ%\scripts\win_boot_watchdog.py" >> "%LOGDIR%\win_boot_watchdog.log" 2>&1

endlocal
