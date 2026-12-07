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


def load_config() -> tuple[str, str]:
    url = ""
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


def main() -> None:
    url, token = load_config()
    if not url:
        print("请先创建 config.json 或用命令行传后端地址，见 README.md")
        input("按回车退出...")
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


if __name__ == "__main__":
    main()
