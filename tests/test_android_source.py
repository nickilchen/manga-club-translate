# -*- coding: utf-8 -*-
"""Android 源码静态回归测试（不需要 Android SDK，防止编译期冲突复发）。"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAIN = (ROOT / "mobile" / "app" / "src" / "main" / "java" / "com"
        / "nickchen" / "mangaclub" / "MainActivity.java")


def test_no_immersive_override_conflict():
    """新版 Android SDK 的 Activity 有 public setImmersive(boolean)。

    子类若定义 private void setImmersive(boolean)，会以更弱的访问权限覆盖
    父类方法而编译失败（attempting to assign weaker access privileges）。
    自定义的全屏逻辑必须换名（如 applyImmersive），不能和框架方法同签名。
    """
    src = MAIN.read_text(encoding="utf-8")
    assert "private void setImmersive(" not in src, \
        "setImmersive(boolean) 与 Activity 基类冲突，应改名为 applyImmersive"
    assert "void applyImmersive(boolean" in src, \
        "全屏逻辑改名后的方法 applyImmersive 应存在"
    assert "applyImmersive(true)" in src and "applyImmersive(false)" in src, \
        "两处调用点应同步改名为 applyImmersive"
