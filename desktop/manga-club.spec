# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 配置：自包含桌面版（内置 FastAPI 后端 + WebUI，不依赖远程服务器）。"""
from PyInstaller.utils.hooks import collect_submodules

src = '../src'

a = Analysis(
    ['main.py'],
    pathex=[src],
    binaries=[],
    # 把核心模块和WebUI作为数据打包，运行时通过 sys._MEIPASS 找到
    datas=[
        (src + '/webapp.py', '.'),
        (src + '/webui.html', '.'),
        (src + '/manga18_dl.py', '.'),
        (src + '/manga18_translate.py', '.'),
        (src + '/manga_pipeline.py', '.'),
    ],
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
    ] + collect_submodules('uvicorn'),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # 排除用不到的大依赖，控制体积
    excludes=['torch', 'transformers', 'cv2', 'onnxruntime', 'numpy',
              'paddleocr', 'rapidocr_onnxruntime', 'PIL'],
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
