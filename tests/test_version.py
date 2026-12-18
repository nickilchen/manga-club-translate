# -*- coding: utf-8 -*-
"""版本信息显示的单测：单一来源、tag 归一、写回、资源生成、三处引用。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
DESKTOP = ROOT / "desktop"
sys.path.insert(0, str(SRC))
import version as ver  # noqa: E402


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_normalize_various_tags():
    assert ver.normalize("v1.2.3") == "1.2.3"
    assert ver.normalize("V2.0.0") == "2.0.0"
    assert ver.normalize("1.2") == "1.2.0"
    assert ver.normalize("  1.2.3  ") == "1.2.3"
    with pytest.raises(ValueError):
        ver.normalize("latest")
    with pytest.raises(ValueError):
        ver.normalize("1.2.3.4.5")


def test_version_tuple_pads_to_four():
    assert ver.version_tuple("1.2.3") == (1, 2, 3, 0)
    assert ver.version_tuple("2.0") == (2, 0, 0, 0)


def test_title_contains_version():
    t = ver.title("1.2.3")
    assert "1.2.3" in t
    assert ver.APP_NAME in t


def test_set_version_rewrites_only_version_line(tmp_path):
    sv = load("set_version", DESKTOP / "set_version.py")
    target = tmp_path / "version.py"
    target.write_text(
        'VERSION = "1.0.0"\nAPP_NAME = "Manga Club Translate"\n',
        encoding="utf-8",
    )
    out = sv.set_version(target, "v2.3.4")
    assert out == "2.3.4"
    text = target.read_text(encoding="utf-8")
    assert 'VERSION = "2.3.4"' in text
    assert 'APP_NAME = "Manga Club Translate"' in text  # 其他行未动


def test_make_version_info_renders_current_version():
    mvi = load("make_version_info", DESKTOP / "make_version_info.py")
    text = mvi.render("3.4.5")
    assert "filevers=(3, 4, 5, 0)" in text
    assert "ProductVersion', u'3.4.5'" in text
    assert "FileVersion', u'3.4.5.0'" in text
    assert ver.APP_NAME in text


def test_exe_title_uses_version_module():
    """desktop/main.py 的标题应来自 version.title()，不再是硬编码字符串。"""
    main_src = (DESKTOP / "main.py").read_text(encoding="utf-8")
    assert "version.title()" in main_src
    assert "APP_TITLE" in main_src


def test_webapp_exposes_version():
    """后端 /api/system 应返回版本号。"""
    src = (SRC / "webapp.py").read_text(encoding="utf-8")
    assert '"version": app_version.VERSION' in src


def test_webui_shows_version_badge():
    html = (SRC / "webui.html").read_text(encoding="utf-8")
    assert 'id="appVer"' in html
    assert "sys.version" in html


def test_exe_spec_bundles_v3_pipeline():
    """桌面 exe 必须内置 manga_v3.py，否则 engine=v3 在 exe 里会导入失败。"""
    spec_text = (DESKTOP / "manga-club.spec").read_text(encoding="utf-8")
    assert "src + '/manga_v3.py'" in spec_text

    main_text = (DESKTOP / "main.py").read_text(encoding="utf-8")
    assert "MANGA_V3_MODEL_DIR" in main_text
