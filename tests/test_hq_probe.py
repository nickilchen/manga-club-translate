# -*- coding: utf-8 -*-
"""HQ/VLM 可用性探测回归。

以前 health 硬编码宣称「PaddleOCR-VL-For-Manga 可用」，但 .vlvenv 和权重
经常没装，用户勾了「极致精度」只会拿到 failed 任务。现在 health 按文件
实存情况如实上报，缺依赖时 /ocr/hq 直接 503。这些用例用 monkeypatch 造
文件状态，不依赖真实模型。
"""
from __future__ import annotations

import app


def _patch_env(monkeypatch, *, venv: bool, worker: bool, weights: bool, tmp_path,
               tf_ver="4.57.1"):
    # 版本探测结果用缓存注入，避免真起子进程；None=让探测走文件检查后认为缺件
    monkeypatch.setattr(app, "_HQ_PROBE_CACHE", (True, tf_ver))
    monkeypatch.setattr(app, "VL_PY", str(tmp_path / "venv" / "python"))
    monkeypatch.setattr(app, "VL_WORKER", str(tmp_path / "vl_worker.py"))
    base = tmp_path / "ocr"
    base.mkdir(exist_ok=True)
    monkeypatch.setattr(app, "_BASE_DIR", str(base))
    if venv:
        (tmp_path / "venv").mkdir(exist_ok=True)
        (tmp_path / "venv" / "python").write_bytes(b"x")
    if worker:
        (tmp_path / "vl_worker.py").write_bytes(b"x")
    if weights:
        md = base / "models" / "vl_manga"
        md.mkdir(parents=True, exist_ok=True)
        (md / "model.safetensors").write_bytes(b"x")


def test_probe_unavailable_when_nothing_installed(monkeypatch, tmp_path):
    _patch_env(monkeypatch, venv=False, worker=False, weights=False, tmp_path=tmp_path)
    desc, ok = app._hq_probe()
    assert ok is False
    assert "未安装" in desc
    assert ".vlvenv" in desc and "vl_manga" in desc


def test_probe_unavailable_when_partial(monkeypatch, tmp_path):
    _patch_env(monkeypatch, venv=True, worker=True, weights=False, tmp_path=tmp_path)
    desc, ok = app._hq_probe()
    assert ok is False
    assert "vl_manga" in desc
    assert ".vlvenv" not in desc  # 已装的不该再报缺失


def test_probe_available_when_all_present(monkeypatch, tmp_path):
    _patch_env(monkeypatch, venv=True, worker=True, weights=True, tmp_path=tmp_path)
    desc, ok = app._hq_probe()
    assert ok is True
    assert "PaddleOCR-VL" in desc


def test_health_reports_hq_available_field(monkeypatch, tmp_path):
    _patch_env(monkeypatch, venv=False, worker=False, weights=False, tmp_path=tmp_path)
    d = app.health()
    assert d["hq_available"] is False
    assert "未安装" in d["hq_model"]


def test_ocr_hq_rejects_missing_deps(monkeypatch, tmp_path):
    """缺依赖时 /ocr/hq 应直接 503，不让用户白等定位气泡。"""
    import asyncio
    from fastapi import HTTPException

    _patch_env(monkeypatch, venv=False, worker=False, weights=False, tmp_path=tmp_path)

    # 最小 awaitable 替身（路由只调用 file.read()）
    class FakeFile:
        async def read(self):
            return b"fake"

    uf = FakeFile()
    try:
        asyncio.run(app.ocr_hq(file=uf, render=True, lang="ko"))
    except HTTPException as e:
        assert e.status_code == 503
        assert "极致精度" in e.detail
    else:
        raise AssertionError("缺依赖时 /ocr/hq 未抛 503")
