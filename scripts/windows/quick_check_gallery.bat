@echo off
chcp 65001 >nul
echo ============================================================
echo nhentai 画廊快速检查工具
echo ============================================================
echo.
echo 此工具用于检查画廊数据是否正确提取
echo.
set /p GALLERY_ID="请输入画廊 ID (例如 658455): "
set /p PROXY="代理地址 (默认 http://127.0.0.1:7890): "
if "%PROXY%"=="" set PROXY=http://127.0.0.1:7890

echo.
echo 正在检查画廊 %GALLERY_ID%...
echo.

python nhentai_dl.py download %GALLERY_ID% --proxy %PROXY% --debug -o temp_check

echo.
echo ============================================================
echo 检查完成！
echo.
echo 如果看到：✓ 从 JSON 提取: gallery_id=XXX, media_id=YYY
echo 说明数据提取成功！
echo.
echo 如果下载的内容不对，请检查：
echo 1. debug 目录下的 HTML 文件
echo 2. 运行: python analyze_gallery_html.py debug\nhentai_gallery_%GALLERY_ID%.html
echo ============================================================
pause
