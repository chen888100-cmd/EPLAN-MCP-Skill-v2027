@echo off
chcp 65001 >nul
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0一键生成配置.ps1" -Mode discovery -SaveToFile -NoPause
echo.
pause
