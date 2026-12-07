@echo off
rem ============================================================
rem  manga18 club downloader - one-time environment setup (Windows)
rem
rem  What it does:
rem    1. finds a Python that has tkinter (needed by the GUI)
rem    2. creates a local virtual env in .venv
rem    3. installs Pillow into it (needed by "burn translation into image")
rem
rem  Run this once. Afterwards just double-click start_gui.bat.
rem  If you skip this step the tool still works - download and the
rem  plain-text translation mode need nothing but the standard library.
rem ============================================================
setlocal
chcp 65001 >nul 2>nul
cd /d "%~dp0"

echo ============================================================
echo  Setting up the environment (one time only)
echo ============================================================
echo.

set "BASE="
for %%P in ("py -3" "python" "D:\Program Files\Python314\python.exe" "C:\Python314\python.exe" "C:\Python313\python.exe" "C:\Python312\python.exe" "C:\Python311\python.exe") do (
  if not defined BASE (
    %%~P -c "import tkinter" >nul 2>nul && set "BASE=%%~P"
  )
)

if not defined BASE (
  echo [X] No Python with tkinter found.
  echo.
  echo     Install Python 3.9+ from https://www.python.org/downloads/
  echo     During installation, tick "tcl/tk and IDLE" - the GUI needs it.
  echo.
  pause
  exit /b 1
)

echo [1/3] Using interpreter: %BASE%
%BASE% -c "import sys; print('      version', sys.version.split()[0])"

if exist ".venv\Scripts\python.exe" (
  echo [2/3] .venv already exists, reusing it.
) else (
  echo [2/3] Creating .venv ...
  %BASE% -m venv ".venv"
  if errorlevel 1 (
    echo [X] Failed to create .venv
    pause
    exit /b 1
  )
)

echo [3/3] Installing Pillow (for burning translations into images) ...
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q --upgrade pip
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check pillow
if errorlevel 1 (
  echo.
  echo [!] Pillow installation failed. Downloads and the "text" translation
  echo     mode still work; only image overlay needs Pillow.
  echo     You can retry later:  .venv\Scripts\python.exe -m pip install pillow
  echo.
  pause
  exit /b 1
)

echo.
echo ============================================================
echo  Done. Now double-click start_gui.bat
echo ============================================================
echo.
".venv\Scripts\python.exe" -c "import PIL, tkinter; print('   Pillow', PIL.__version__, '| tkinter OK')"
echo.
pause
endlocal
