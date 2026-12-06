@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PORT=8080
set HOST=127.0.0.1
if "%MANGA_OUT%"=="" set MANGA_OUT=%cd%\outputs
if "%MANGA_OCR_URL%"=="" set MANGA_OCR_URL=http://127.0.0.1:8000

echo 产物目录 : %MANGA_OUT%
echo OCR 服务 : %MANGA_OCR_URL%
echo 访问地址 : http://%HOST%:%PORT%
echo.

python webapp.py --host %HOST% --port %PORT%
pause
