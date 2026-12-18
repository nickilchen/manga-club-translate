#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Manga Club Translate 自包含桌面版。

exe 内置完整后端（FastAPI + 抓取 + 翻译 + WebUI），启动后在本地回环地址
起一个 HTTP 服务，WebView 直接加载 127.0.0.1，不依赖任何远程服务器或域名。

默认完整离线：OCR 识别 + 翻译都在本机（NLLB ONNX），不联网、不需要 API key。
首次识别外语/翻译时自动从国内镜像下载模型到 exe 同目录 models/，之后离线可用。

可选配置（都放在 exe 同目录，没有也能启动）：
  desktop_config.json  高级项：{"engine": "localmt", "port": 0}
                       engine 可选 localmt(完整离线) / ocr(识别离线+翻译在线) / local(外部服务)
  manga18_config.json  仅 ocr/vision 引擎的在线翻译 API 才需要
"""
from __future__ import annotations

import json
import multiprocessing
import os
import socket
import sys
from pathlib import Path

import webview

# 版本号唯一来源 src/version.py（spec 里 pathex 已含 src，源码运行时 sys.path 亦已设置）
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import version  # noqa: E402

APP_TITLE = version.title()


def app_dir() -> Path:
    """PyInstaller onefile 解包后 __file__ 指向临时目录，用 sys.executable 定位 exe 同目录。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def bundle_dir() -> Path:
    """PyInstaller 把 datas 解包到 sys._MEIPASS；源码运行时就是本文件目录。"""
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))


def read_json(path: Path) -> dict:
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def free_port() -> int:
    """让系统分配一个空闲端口。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def run_server(port: int) -> None:
    """子进程入口：配置环境变量后启动内置 FastAPI 后端。

    必须放在模块顶层，Windows 的 spawn 才能 pickle 到这个函数。
    """
    root = app_dir()
    cfg = read_json(root / "desktop_config.json")
    mt = read_json(root / "manga18_config.json")

    # 产物写入 exe 同目录，用户好找
    os.environ["MANGA_OUT"] = str(root / "outputs")
    # 口令留空：本地回环只有本机能访问，不需要鉴权
    os.environ["MANGA_TOKEN"] = ""
    # 默认完整离线：本地 OCR 识别 + 本地 NLLB 翻译，全程不联网、不连任何服务。
    # 模型下载到 exe 同目录的 models/（可写、跨版本持久）；国内镜像多源回退。
    os.environ["MANGA_OCR_MODELS"] = str(root / "models")
    os.environ["MANGA_TRANSLATE_MODELS"] = str(root / "models" / "nllb")
    # v3.2 整页流水线模型也放在 exe 同目录 models/v3，跨版本持久、不随 exe 解包目录消失
    os.environ["MANGA_V3_MODEL_DIR"] = str(root / "models" / "v3")
    ocr = str(cfg.get("ocr_url", "")).strip()
    if ocr:
        # 用户显式配了外部 manga-ocr 服务并指定 engine=local 时才走它
        os.environ["MANGA_OCR_URL"] = ocr
    engine = str(cfg.get("engine") or "localmt").strip().lower()
    os.environ["MANGA_OCR_ENGINE"] = engine
    if engine == "local" and ocr:
        os.environ["MANGA_OCR_URL"] = ocr

    # 翻译 API 配置写进环境变量，manga18_translate 会读取
    if mt.get("api_base"):
        os.environ["MANGA18_API_BASE"] = str(mt["api_base"])
    if mt.get("api_key"):
        os.environ["MANGA18_API_KEY"] = str(mt["api_key"])
    if mt.get("model"):
        os.environ["MANGA18_MODEL"] = str(mt["model"])

    # 让 webapp 从 bundle 目录找 webui.html 等文件
    sys.path.insert(0, str(bundle_dir()))
    os.chdir(str(root))

    import uvicorn
    import webapp

    uvicorn.run(webapp.app, host="127.0.0.1", port=port, log_level="warning")


def show_error(message: str) -> None:
    """无控制台的 --windowed 模式不能用 input()/print() 与用户交互。"""
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(0, message, APP_TITLE, 0x10)
        return
    except Exception:
        pass
    html = (
        "<!doctype html><meta charset='utf-8'>"
        "<body style='font-family:sans-serif;padding:32px;background:#fff;color:#222'>"
        "<h2>启动失败</h2><pre style='white-space:pre-wrap'></pre></body>"
    ).replace("</pre>", message.replace("<", "&lt;") + "</pre>")
    webview.create_window(APP_TITLE, html=html, width=640, height=360)
    webview.start()


def _excepthook(exc_type, exc, tb) -> None:
    """无控制台模式下把未捕获异常写进 exe 同目录日志，不弹 traceback 框。"""
    import traceback

    try:
        (app_dir() / "error.log").write_text(
            "".join(traceback.format_exception(exc_type, exc, tb)), encoding="utf-8"
        )
    except Exception:
        pass
    show_error(f"程序运行出错，详情见 exe 同目录的 error.log：\n{exc}")


def main() -> None:
    cfg = read_json(app_dir() / "desktop_config.json")
    port = int(cfg.get("port") or 0) or free_port()
    url = f"http://127.0.0.1:{port}/"

    # Windows 必须用 spawn；冻结环境需要指向自身 exe 避免递归启动
    if sys.platform == "win32" and getattr(sys, "frozen", False):
        multiprocessing.freeze_support()
    ctx = multiprocessing.get_context("spawn")
    server = ctx.Process(target=run_server, args=(port,), daemon=True)
    server.start()

    class Api:
        """暴露给前端 JS：在桌面版里可靠地打开阅读器新窗口。

        网页里 <a target=_blank> 在 pywebview 里不一定会开新窗口（常被吞掉），
        前端检测到 pywebview 环境后改调这里，由 Python 显式创建窗口。
        """
        def open_reader(self, href: str = "/reader"):
            if not isinstance(href, str) or not href.startswith("/"):
                href = "/reader"
            base = f"http://127.0.0.1:{port}"
            webview.create_window(
                "书架 · 在线阅读",
                base + href,
                width=1180,
                height=860,
                min_size=(820, 560),
                background_color="#FFFFFF",
            )

    webview.create_window(
        APP_TITLE,
        url,
        js_api=Api(),
        width=1280,
        height=860,
        min_size=(900, 600),
        background_color="#FFFFFF",
    )
    try:
        webview.start()
    finally:
        if server.is_alive():
            server.terminate()
        server.join(timeout=5)


if __name__ == "__main__":
    sys.excepthook = _excepthook
    try:
        main()
    except Exception:
        _excepthook(*sys.exc_info())
