@echo off
title 杀死nginx服务器
@echo 杀死进程中...
taskkill /f /t /im nginx.exe
@echo.