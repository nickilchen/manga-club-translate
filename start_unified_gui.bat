@echo off
chcp 65001 >nul
title 漫画下载器 - manga18 & nhentai

python unified_gui.py

if errorlevel 1 pause
