@echo off
chcp 65001 >nul
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0一键安装环境.ps1" -NoPause
echo.
pause
