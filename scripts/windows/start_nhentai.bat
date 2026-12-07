@echo off
chcp 65001 >nul
title nhentai 下载工具

python nhentai_dl.py %*

if errorlevel 1 pause
