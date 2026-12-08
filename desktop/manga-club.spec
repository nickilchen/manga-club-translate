# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 配置：自包含桌面版（内置 FastAPI 后端 + WebUI + 本地 OCR，不依赖远程服务器）。"""
from PyInstaller.utils.hooks import collect_submodules, collect_all

src = '../src'

# 内置 OCR：rapidocr-onnxruntime 自带中英检测+识别模型，onnxruntime 带原生 DLL。
# collect_all 把它们的 datas / binaries / hiddenimports 一并收进来，缺一就跑不起来。
ocr_datas, ocr_binaries, ocr_hidden = collect_all('rapidocr_onnxruntime')
ort_datas, ort_binaries, ort_hidden = collect_all('onnxruntime')
# 离线翻译：tokenizers 带 Rust 原生扩展，必须 collect；onnxruntime 已含在上面
tok_datas, tok_binaries, tok_hidden = collect_all('tokenizers')

a = Analysis(
    ['main.py'],
    pathex=[src],
    binaries=ocr_binaries + ort_binaries + tok_binaries,
    # 把核心模块和 WebUI 作为数据打包，运行时通过 sys._MEIPASS 找到
    datas=[
        (src + '/webapp.py', '.'),
        (src + '/webui.html', '.'),
        (src + '/manga18_dl.py', '.'),
        (src + '/manga18_translate.py', '.'),
        (src + '/manga18_freetrans.py', '.'),
        (src + '/manga18_ocr.py', '.'),
        (src + '/manga18_local_translate.py', '.'),
        (src + '/manga18_paddleocr.py', '.'),
        (src + '/manga18_ppocr.py', '.'),
        (src + '/manga_ocr_bridge.py', '.'),
        (src + '/manga_pipeline.py', '.'),
    ] + ocr_datas + ort_datas + tok_datas,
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
    ] + collect_submodules('uvicorn') + ocr_hidden + ort_hidden + tok_hidden,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # 排除用不到的大依赖，控制体积：这些属于在线 OCR / VLM 路线，内置引擎用不上
    excludes=['torch', 'transformers', 'cv2', 'paddleocr', 'argostranslate'],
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
)
