# -*- coding: utf-8 -*-
"""回归测试：webapp 镜像必须自带嵌字回图所需的 Pillow + 中文字体。

背景：CPU webapp 镜像曾漏装 Pillow，默认 overlay 模式一起步就在
manga_pipeline.run() 抛 `嵌字回图需要 Pillow`。当时 GPU/OC镜像都有，
唯独 webapp 的 requirements/Dockerfile 没有，属于极易复发的清单遗漏。
这里把「清单里必须有这两样」固化成断言，改依赖时不会再悄悄漏掉。
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _text(rel: str) -> str:
    p = ROOT / rel
    assert p.is_file(), f"缺少文件：{rel}"
    return p.read_text(encoding="utf-8", errors="replace")


def _has_pillow_spec(requirements_text: str) -> bool:
    """ requirements 里 pillow 行是否存在（大小写/下划线不敏感）。"""
    for line in requirements_text.splitlines():
        s = line.strip().lower()
        if not s or s.startswith("#"):
            continue
        name = s.split("==")[0].split(">=")[0].split("~=")[0].split("<")[0]
        if name.replace("_", "-") == "pillow":
            return True
    return False


def test_webapp_requirements_include_pillow():
    assert _has_pillow_spec(_text("deploy/requirements-webapp.txt")), (
        "deploy/requirements-webapp.txt 缺少 pillow —— 默认 overlay 模式会抛 "
        "TranslateError: 嵌字回图需要 Pillow"
    )


def test_gpu_requirements_include_pillow():
    assert _has_pillow_spec(_text("deploy/requirements-gpu.txt")), (
        "deploy/requirements-gpu.txt 缺少 pillow"
    )


def test_webapp_dockerfile_installs_cjk_font():
    df = _text("deploy/Dockerfile").lower()
    assert "fonts-noto-cjk" in df, "deploy/Dockerfile 未安装中文字体 fonts-noto-cjk"


def test_gpu_dockerfile_installs_cjk_font():
    df = _text("deploy/Dockerfile.gpu").lower()
    assert "fonts-noto-cjk" in df, "deploy/Dockerfile.gpu 未安装中文字体 fonts-noto-cjk"


def test_ocr_requirements_include_pillow():
    """OCR 镜像是服务端出图链路，同样不能缺 Pillow。"""
    assert _has_pillow_spec(_text("src/ocr/requirements-docker.txt")), (
        "src/ocr/requirements-docker.txt 缺少 pillow"
    )
