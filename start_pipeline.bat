@echo off
chcp 65001 >nul
title 漫画一键汉化 - manga18.club
cd /d "%~dp0"

rem 和 start_gui.bat 同样的找 Python 逻辑：优先项目自己的 .venv（它才保证有 Pillow）
set "PYEXE="
if exist ".venv\Scripts\python.exe" set "PYEXE=.venv\Scripts\python.exe"
if not defined PYEXE where py >nul 2>nul && set "PYEXE=py -3"
if not defined PYEXE ( where python >nul 2>nul && set "PYEXE=python" )

if not defined PYEXE (
  echo 没找到 Python。请先装 Python 3.8+（安装时勾上 tcl/tk，否则没有界面）。
  pause
  exit /b 1
)

echo 提示：这个界面要连本机的 manga-ocr 服务，先确认它已经启动：
echo        cd manga-ocr ^&^& python app.py
echo.
echo 服务没起来也能打开界面，点「测一下」会告诉你缺什么。
echo.

%PYEXE% "manga_pipeline_gui.py"
if errorlevel 1 (
  echo.
  echo 程序异常退出。按任意键关闭。
  pause >nul
)
