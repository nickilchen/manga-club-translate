@echo off
rem ============================================================
rem  manga18.club downloader - GUI launcher (Windows)
rem  Double-click this file to open the graphical interface.
rem ============================================================
setlocal
chcp 65001 >nul 2>nul
cd /d "%~dp0"

set "PYEXE="

rem Prefer the project's own .venv - it is the one created by setup_env.bat and
rem the only one guaranteed to have Pillow (needed for image overlay).
rem Use python.exe (not pythonw.exe) so that import errors stay visible instead
rem of silently doing nothing.
if exist ".venv\Scripts\python.exe" set "PYEXE=.venv\Scripts\python.exe"

if not defined PYEXE where py >nul 2>nul && set "PYEXE=py -3"
if not defined PYEXE ( where python >nul 2>nul && set "PYEXE=python" )
if not defined PYEXE if exist "D:\Program Files\Python314\python.exe" set "PYEXE=D:\Program Files\Python314\python.exe"
if not defined PYEXE if exist "C:\Python313\python.exe" set "PYEXE=C:\Python313\python.exe"

if not defined PYEXE (
  echo Python not found. Please install Python 3.8+ from https://www.python.org/downloads/
  echo Remember to tick "tcl/tk and IDLE" during installation.
  pause
  exit /b 1
)

echo Starting GUI with: %PYEXE%
if not exist ".venv\Scripts\python.exe" (
  echo Note: no .venv found. "burn translation into image" needs Pillow.
  echo       Run setup_env.bat once to enable it.
)
%PYEXE% "manga18_gui.py"
if errorlevel 1 (
  echo.
  echo The program exited with an error. Press any key to close.
  pause >nul
)
endlocal
