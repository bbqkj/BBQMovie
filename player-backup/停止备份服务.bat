@echo off
chcp 936 >nul
set "FOUND="
for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":19998" ^| findstr "LISTENING"') do set "FOUND=%%a"
if not defined FOUND (
    echo [--] 备份服务没有在运行
    goto :eof
)
taskkill /f /pid %FOUND% >nul 2>&1
echo [OK] 已停止备份服务，PID=%FOUND%
