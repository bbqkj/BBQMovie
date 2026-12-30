@echo off
title nginx服务器
@echo 杀死进程中...
taskkill /f /t /im nginx.exe
@echo.
@echo 正在运行中...

cd /d "%~dp0"

rem 按照指定配置去启动nginx
nginx.exe -c conf/nginx.conf
@echo.