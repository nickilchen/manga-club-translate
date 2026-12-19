# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 配置：自包含桌面版（内置 FastAPI 后端 + WebUI + 本地 OCR，不依赖远程服务器）。"""
from PyInstaller.utils.hooks import collect_submodules, collect_all
import subprocess
import sys
from pathlib import Path

src = '../src'

# 版本资源：从 src/version.py 生成，让 exe 右键属性里显示版本。
# CI 打 tag 时先跑 set_version.py 更新 VERSION，这里读到的就是 tag 版本。
# PyInstaller 用 exec(code, spec_namespace) 执行本文件，namespace 里没有 __file__，
# 但会注入 SPECPATH（spec 所在目录）。本地直接 python 跑本文件时用 cwd 兜底。
_here = Path(SPECPATH) if 'SPECPATH' in globals() else Path.cwd()
subprocess.run([sys.executable, str(_here / 'make_version_info.py')], check=True)
version_file = str(_here / 'version_info.txt')

# 内置 OCR：rapidocr-onnxruntime 自带中英检测+识别模型，onnxruntime 带原生 DLL。
# collect_all 把它们的 datas / binaries / hiddenimports 一并收进来，缺一就跑不起来。
ocr_datas, ocr_binaries, ocr_hidden = collect_all('rapidocr_onnxruntime')
ort_datas, ort_binaries, ort_hidden = collect_all('onnxruntime')
# RapidOCR 强依赖 opencv(cv2)/shapely/pyclipper 的原生扩展：
# import rapidocr_onnxruntime 会立刻 import cv2，缺它 have_engine() 直接返回 False，
# 界面就会报“内置 OCR 引擎未装”。这三个必须显式 collect，且绝不能进 excludes。
cv2_datas, cv2_binaries, cv2_hidden = collect_all('cv2')
shp_datas, shp_binaries, shp_hidden = collect_all('shapely')
pc_datas, pc_binaries, pc_hidden = collect_all('pyclipper')
# 离线翻译：tokenizers 带 Rust 原生扩展，必须 collect；onnxruntime 已含在上面
tok_datas, tok_binaries, tok_hidden = collect_all('tokenizers')

a = Analysis(
    ['main.py'],
    pathex=[src],
    binaries=ocr_binaries + ort_binaries + tok_binaries + cv2_binaries + shp_binaries + pc_binaries,
    # 把核心模块和 WebUI 作为数据打包，运行时通过 sys._MEIPASS 找到
    datas=[
        (src + '/webapp.py', '.'),
        (src + '/version.py', '.'),
        (src + '/webui.html', '.'),
        (src + '/reader.html', '.'),
        (src + '/manga18_dl.py', '.'),
        (src + '/manga18_translate.py', '.'),
        (src + '/manga18_freetrans.py', '.'),
        (src + '/manga18_ocr.py', '.'),
        (src + '/manga18_local_translate.py', '.'),
        (src + '/manga18_paddleocr.py', '.'),
        (src + '/manga18_ppocr.py', '.'),
        (src + '/manga_ocr_bridge.py', '.'),
        (src + '/manga_pipeline.py', '.'),
        (src + '/manga_v3.py', '.'),
        (src + '/manga_gpu.py', '.'),
        (src + '/manga_llm.py', '.'),
        (src + '/manga_reader.py', '.'),
        (src + '/site_sources.py', '.'),
        (src + '/model_sources.py', '.'),
        (src + '/manga_persist.py', '.'),
    ] + ocr_datas + ort_datas + tok_datas + cv2_datas + shp_datas + pc_datas,
    hiddenimports=[
        'webview',
        'webview.platforms.win32',
        'uvicorn',
        'uvicorn.logging',
        'uvicorn.loops',
        'uvicorn.loops.auto',
        'uvicorn.protocols',
        'uvicorn.protocols.http',
        'uvicorn.protocols.http.auto',
        'uvicorn.protocols.websockets',
        'uvicorn.protocols.websockets.auto',
        'uvicorn.lifespan',
        'uvicorn.lifespan.off',
        'fastapi',
        'anyio',
        'requests',
        'multiprocessing',
        'multiprocessing.spawn',
    ] + collect_submodules('uvicorn') + ocr_hidden + ort_hidden + tok_hidden + cv2_hidden + shp_hidden + pc_hidden,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # 排除用不到的大依赖，控制体积：这些属于在线 OCR / VLM 路线，内置引擎用不上。
    # 注意：cv2/opencv 绝不能排除——内置 RapidOCR 的 import 链强依赖它。
    excludes=['torch', 'transformers', 'paddleocr', 'argostranslate'],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='MangaClub',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,                      # 无控制台窗口
    disable_windowed_traceback=True,    # 错误写入 error.log
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=None,
    version=version_file,
)
