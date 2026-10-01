@echo off
rem vc-boot: 开机自启 VoiceCut（宿舍断电恢复链一环）
rem 链路：BIOS 来电自启 → Windows 自动登录 → 本启动项 → 服务 + morning resume
rem 静默运行：本 cmd 由 hiddenrun.vbs 拉起，无窗口。
rem 重复开机无害：服务被 8765 占用检测挡住；morning resume 幂等。

setlocal
chcp 65001 >nul
set "PROJ=C:\Users\FrostStarInquire\Desktop\VoiceCut"
set "PY=%PROJ%\.venv\Scripts\python.exe"
set "LOGDIR=%PROJ%\workdir\logs"

if not exist "%LOGDIR%" mkdir "%LOGDIR%"

rem 1) VoiceCut 服务（8765）：已被占用说明服务已在跑（或别的实例），跳过
rem    --no-reload 必须：reloader 会派子进程，断电恢复场景下多一层进程树
rem    就多一分不干净退出的风险。
netstat -ano | findstr /R ":8765 .*LISTENING" >nul 2>&1
if errorlevel 1 (
  "%PY%" "%PROJ%\voicecut.py" --no-reload --no-browser >> "%PROJ%\workdir\server_stdout.log" 2>&1
)

rem 2) morning resume：等 API 就绪后检查 A/B 实验是否需要续跑（幂等、自灭）
start "" /B "%PY%" "%PROJ%\scripts\win_morning_resume.py" >> "%LOGDIR%\win_morning_resume.log" 2>&1

endlocal
