@echo off
title nginx服务器
@echo 杀死进程中...
taskkill /f /t /im nginx.exe
@echo.
@echo 正在运行中...

cd /d "%~dp0"

rem 如果启动前已经启动nginx并记录下pid文件，会kill指定进程
nginx.exe -s stop
rem 测试配置文件语法正确性
nginx.exe -t -c conf/nginx.conf
rem 显示版本信息
nginx.exe -v
rem 按照指定配置去启动nginx
nginx.exe -c conf/nginx.conf
@echo.