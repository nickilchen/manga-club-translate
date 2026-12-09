# -*- coding: utf-8 -*-
"""pytest 公共配置。

两件事：

1. 把 `src/` 加进 `sys.path` —— 项目模块之间是同目录 import，测试从 `tests/` 跑，
   不设置 PYTHONPATH 就会 `ModuleNotFoundError: manga18_dl`。
2. 补齐几个历史测试用到的 fixture（`tmp` / `url` / `out` / `work`）。
   这些测试原本是 `python tests/test_all.py` 那种脚本式跑法，后来改成 pytest
   函数却没带 fixture 定义，于是长期处于 error 状态。这里一次补上，
   让 `pytest` 从仓库根目录也能直接跑。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
for p in (str(SRC), str(SRC / "ocr"), str(ROOT / "tests")):
    if p not in sys.path:
        sys.path.insert(0, p)


@pytest.fixture()
def tmp(tmp_path: Path) -> Path:
    """历史测试用的名字（`tmp`），语义等同 tmp_path。"""
    return tmp_path


@pytest.fixture()
def work(tmp_path: Path) -> Path:
    """翻译链路测试的工作目录（测试内部会自己创建/清理）。"""
    return tmp_path / "work"


@pytest.fixture()
def out(tmp_path: Path) -> Path:
    p = tmp_path / "out"
    p.mkdir(parents=True, exist_ok=True)
    return p


@pytest.fixture(scope="session")
def site():
    """起 test_all 里的假站点，返回 base URL；整个会话共用一个。"""
    import test_all
    srv = test_all.start_site()
    try:
        yield f"http://127.0.0.1:{test_all.PORT}"
    finally:
        test_all._stop_server(srv)


@pytest.fixture()
def url(site: str) -> str:
    return site


# --------------------------------------------------------------------------
# 按环境跳过
# --------------------------------------------------------------------------
# 两类测试不该在无人值守的 CI/沙盒里跑：
#   1. tkinter 界面测试 —— 没有 DISPLAY 必崩（不是代码问题）
#   2. nhentai 的 search/pagination —— 是交互式手工脚本（input() + 真实网络），
#      被误写成了 test_ 函数。保留原文件，只在 pytest 收集时跳过。
_INTERACTIVE = {"test_nhentai_search.py", "test_nhentai_pagination.py"}


def _gui_available() -> bool:
    """真的试着开一个 Tk 窗口。

    只看 `DISPLAY` 环境变量不够：容器里常把它设成 `:0` 但根本没有 X 服务，
    于是测试一路跑到 `TclError: couldn't connect to display` 才炸。
    """
    try:
        import tkinter
        root = tkinter.Tk()
        root.destroy()
        return True
    except Exception:  # noqa: BLE001
        return False


def pytest_collection_modifyitems(config, items):
    gui_ok = _gui_available()
    for item in items:
        fname = Path(str(item.fspath)).name
        if fname in _INTERACTIVE:
            item.add_marker(pytest.mark.skip(reason="交互式手工脚本（input + 真实网络）"))
        elif item.name == "test_gui" and not gui_ok:
            item.add_marker(pytest.mark.skip(reason="没有可用的图形显示，跳过 tkinter 界面测试"))
