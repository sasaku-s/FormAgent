@echo off
chcp 65001 >nul
echo 正在打开 FormAgent V2 工作台，请稍候...
echo http://127.0.0.1:8021/
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start_web.ps1" -Action start
if not errorlevel 1 exit /b 0
echo [错误] FormAgent V2 启动失败，请查看上方提示或 D:\OcraWorkSpace\FormAgent-v2-preview\logs\v2_stderr.log，按任意键关闭。
pause >nul
exit /b 1
