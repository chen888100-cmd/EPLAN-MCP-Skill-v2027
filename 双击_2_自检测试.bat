@echo off
chcp 65001 >nul
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0自检测试.ps1" -NoPause
echo.
pause
