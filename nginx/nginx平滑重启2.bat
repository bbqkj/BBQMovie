@echo off
title nginx服务器
@echo.
@echo 正在运行中...
rem 测试配置文件语法正确性
nginx.exe -t -c conf/nginx.conf
rem 显示版本信息
nginx.exe -v
rem 按照指定配置去启动nginx
nginx -s reload
@echo.
pause