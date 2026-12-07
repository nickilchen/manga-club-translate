#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Windows 桌面壳：用系统 WebView2 加载后端 Web 服务。

后端地址与口令从同目录 config.json 读取，也支持命令行参数：
    manga-club.exe https://clu.nickchen.dpdns.org <token>

config.json 格式：
    {"url": "https://clu.nickchen.dpdns.org", "token": "你的口令"}
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import webview


def app_dir() -> Path:
    """PyInstaller onefile 里 __file__ 指向临时目录，用 sys._MEIPASS 判定。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


# 内置默认后端：Release 里只提供单文件 exe，不带 config.json。
# 没有外部配置时直接用这个地址打开，避免用户下载后一运行就报错。
DEFAULT_URL = "https://clu.nickchen.dpdns.org"


def load_config() -> tuple[str, str]:
    url = DEFAULT_URL
    token = ""

    # 命令行：exe URL [TOKEN]
    if len(sys.argv) >= 2 and sys.argv[1].startswith("http"):
        url = sys.argv[1].rstrip("/")
        if len(sys.argv) >= 3:
            token = sys.argv[2]
        return url, token

    # 配置文件
    cfg = app_dir() / "config.json"
    if cfg.is_file():
        try:
            d = json.loads(cfg.read_text(encoding="utf-8"))
            url = str(d.get("url", "")).rstrip("/")
            token = str(d.get("token", ""))
        except Exception as e:
            print(f"config.json 读取失败: {e}")

    # 环境变量
    url = os.environ.get("MANGA_URL") or url
    token = os.environ.get("MANGA_TOKEN") or token
    return url, token


def show_error(message: str) -> None:
    """无控制台的 --windowed 模式下不能用 input()/print() 与用户交互。

    优先弹系统 MessageBox；失败则退化为一个显示错误信息的 WebView 窗口。
    绝不调用 input()，否则 sys.stdin 为 None 会抛 RuntimeError。
    """
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(0, message, "Manga Club Translate", 0x10)
        return
    except Exception:
        pass

    html = (
        "<!doctype html><meta charset='utf-8'>"
        "<body style='font-family:sans-serif;padding:32px;background:#fff;color:#222'>"
        "<h2>配置缺失</h2><pre style='white-space:pre-wrap'></pre>"
        "</body>"
    ).replace("</pre>", message.replace("<", "&lt;") + "</pre>")
    webview.create_window("Manga Club Translate", html=html, width=640, height=360)
    webview.start()


def main() -> None:
    url, token = load_config()
    if not url:
        show_error(
            "未找到后端地址。\n\n"
            "请在 exe 同目录创建 config.json：\n"
            '  {"url": "https://clu.nickchen.dpdns.org", "token": "你的口令"}\n\n'
            "或用命令行启动：\n"
            "  manga-club.exe https://clu.nickchen.dpdns.org <token>"
        )
        return

    target = f"{url}/?t={token}" if token else f"{url}/"
    webview.create_window(
        "Manga Club Translate",
        target,
        width=1280,
        height=860,
        min_size=(900, 600),
        background_color="#FFFFFF",
    )
    webview.start()


def _excepthook(exc_type, exc, tb):
    """无控制台模式下把未捕获异常写进 exe 同目录的日志，不弹框。"""
    import traceback

    log = app_dir() / "error.log"
    try:
        log.write_text(
            "".join(traceback.format_exception(exc_type, exc, tb)),
            encoding="utf-8",
        )
    except Exception:
        pass
    show_error(f"程序运行出错，详情见 error.log：\n{exc}")


if __name__ == "__main__":
    sys.excepthook = _excepthook
    try:
        main()
    except Exception:
        _excepthook(*sys.exc_info())
