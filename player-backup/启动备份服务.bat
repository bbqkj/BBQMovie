@echo off
chcp 936 >nul
set "PYW=pythonw.exe"
set "SRV=%~dp0persist_server.py"
set "FOUND="
for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":19998" ^| findstr "LISTENING"') do set "FOUND=%%a"
if defined FOUND (
    echo [OK] 备份服务已在运行，PID=%FOUND%
    goto :eof
)
start "" "%PYW%" "%SRV%"
echo [OK] 已启动备份服务（127.0.0.1:19998）
