"""魔塔创空间持久化引导模块测试。

用子进程隔离环境变量，避免 manga_persist 在 import 时锁定的全局状态污染
其它测试。三个场景：魔塔环境重定向 / 本地环境跳过 / 显式关闭。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"


def _probe(env_extra: dict[str, str]) -> dict:
    """在子进程里 import manga_persist，返回其关键状态。"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(SRC)
    env["MANGA_PERSIST"] = ""  # 清掉继承的关闭开关
    for k in ("MANGA_PERSIST_ROOT", "MANGA_PERSIST_SUB", "MANGA_OUT",
              "MANGA_OCR_MODELS", "MANGA_TRANSLATE_MODELS",
              "MANGA_V3_MODEL_DIR", "OLLAMA_MODELS"):
        env.pop(k, None)
    env.update(env_extra)

    code = r"""
import json, os
import manga_persist as m
print("__RESULT__" + json.dumps({
    "enabled": m.ENABLED,
    "base": str(m.BASE),
    "manga_out": os.environ.get("MANGA_OUT", ""),
    "ocr": os.environ.get("MANGA_OCR_MODELS", ""),
    "nllb": os.environ.get("MANGA_TRANSLATE_MODELS", ""),
    "v3": os.environ.get("MANGA_V3_MODEL_DIR", ""),
    "ollama": os.environ.get("OLLAMA_MODELS", ""),
}))
"""
    r = subprocess.run([sys.executable, "-c", code], env=env,
                       capture_output=True, text=True, cwd=str(SRC))
    assert r.returncode == 0, r.stderr
    line = next(x for x in r.stdout.splitlines() if x.startswith("__RESULT__"))
    return json.loads(line[len("__RESULT__"):])


def test_modelscope_redirects_all_paths():
    """模拟魔塔：持久化根存在且可写，全部路径应重定向到根下并建目录。"""
    with tempfile.TemporaryDirectory() as td:
        res = _probe({"MANGA_PERSIST_ROOT": td})
        assert res["enabled"] is True, res
        base = Path(td) / "manga"
        assert res["base"] == str(base)
        assert res["manga_out"] == str(base / "outputs")
        assert res["ocr"] == str(base / "models")
        assert res["nllb"] == str(base / "models" / "nllb")
        assert res["v3"] == str(base / "models" / "v3")
        assert res["ollama"] == str(base / "ollama" / "models")
        # 目录被真实创建
        assert (base / "outputs").is_dir()
        assert (base / "models" / "v3").is_dir()


def test_custom_subdir():
    """MANGA_PERSIST_SUB 可改子目录名；设为空则直接用根。"""
    with tempfile.TemporaryDirectory() as td:
        res = _probe({"MANGA_PERSIST_ROOT": td, "MANGA_PERSIST_SUB": "data"})
        assert res["enabled"] is True
        assert res["base"] == str(Path(td) / "data")
        assert res["manga_out"] == str(Path(td) / "data" / "outputs")

    with tempfile.TemporaryDirectory() as td:
        res = _probe({"MANGA_PERSIST_ROOT": td, "MANGA_PERSIST_SUB": ""})
        assert res["base"] == str(Path(td))


def test_local_environment_skipped():
    """本地环境：持久化根不存在时自动跳过，不改动任何环境变量。"""
    res = _probe({"MANGA_PERSIST_ROOT": "/nonexistent/manga-persist-root-xyz"})
    assert res["enabled"] is False, res
    assert res["manga_out"] == ""


def test_explicit_disable():
    """MANGA_PERSIST=0 显式关闭，即使根存在也不启用。"""
    with tempfile.TemporaryDirectory() as td:
        res = _probe({"MANGA_PERSIST_ROOT": td, "MANGA_PERSIST": "0"})
        assert res["enabled"] is False, res
        assert res["manga_out"] == ""


def test_webapp_imports_persist_first():
    """回归保护：webapp.py 必须在 manga18_* 之前 import manga_persist。"""
    webapp = (SRC / "webapp.py").read_text(encoding="utf-8")
    persist_at = webapp.find("import manga_persist")
    core_at = webapp.find("import manga18_dl")
    assert persist_at != -1, "webapp.py 缺少 manga_persist 导入"
    assert core_at != -1
    assert persist_at < core_at, "manga_persist 必须在 manga18_dl 之前导入"
