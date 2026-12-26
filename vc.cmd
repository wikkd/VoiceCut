@echo off
rem vc -- VoiceCut CLI shim: run vc.py with the project venv python.
rem Pure ASCII only (cmd.exe GBK decode of Chinese comments breaks parsing).
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" "%~dp0vc.py" %*
