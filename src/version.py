# -*- coding: utf-8 -*-
"""全项目唯一版本号来源。

三处显示都从这里读，保证一致：
  1. exe 的 Windows 文件属性（版本资源，由 desktop/make_version_info.py 生成）
  2. exe 窗口标题（desktop/main.py）
  3. WebUI 顶栏（src/webui.html 通过 /api/system）

本地打包默认 1.0.0；CI 打 tag 时 make_version_info.py 会用 tag 号覆盖 VERSION
再打包，所以 Release 里的 exe 显示的就是 tag 版本。
"""
from __future__ import annotations

import re

# 语义化版本号。打 tag（如 v1.2.0）时 CI 会把这里改成 1.2.0。
VERSION = "1.0.0"

APP_NAME = "Manga Club Translate"

_SEMVER = re.compile(r"^\d+\.\d+\.\d+$")


def normalize(tag: str) -> str:
    """把 git tag（v1.2.0 / 1.2）归一成三段版本号；非法则抛 ValueError。"""
    t = tag.strip()
    if t.startswith("v") or t.startswith("V"):
        t = t[1:]
    parts = t.split(".")
    if len(parts) == 2:
        t = t + ".0"
    if not _SEMVER.match(t):
        raise ValueError("非法版本号: %r（应为 v1.2.0 或 1.2.0）" % tag)
    return t


def version_tuple(v: str = VERSION) -> tuple:
    """转成 Windows 版本资源需要的 4 段整数元组，如 1.0.0 -> (1, 0, 0, 0)。"""
    parts = [int(x) for x in v.split(".")][:4]
    while len(parts) < 4:
        parts.append(0)
    return tuple(parts)


def title(v: str = VERSION) -> str:
    """exe 窗口标题。"""
    return "%s v%s" % (APP_NAME, v)
