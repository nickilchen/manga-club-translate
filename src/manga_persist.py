"""魔塔 ModelScope 创空间持久化引导（必须在其它 manga18_* 模块之前导入）。

背景：创空间重启后只有 /mnt/workspace 的数据会保留，容器里其它写入都会丢失。
本模块在进程最早期运行，把「产物目录」和「模型目录」重定向到持久化根下，
让任务记录（.jobs.json）、阅读进度（.reader_progress.json）、
OCR / NLLB / v3 模型以及可选的 Ollama 模型跨重启保留。

设计要点：
  * 本地运行没有 /mnt/workspace 时自动跳过，行为与原来完全一致；
  * Docker 创空间 / 普通 Python 创空间都适用（只要入口是 webapp.py）；
  * 检测到持久化根就强制覆盖相关环境变量，避免 Dockerfile 里硬编码的
    /data/outputs 等「非持久化路径」把重定向顶掉。

可用环境变量：
  MANGA_PERSIST        =0 / false / no / off 关闭重定向（默认开启）
  MANGA_PERSIST_ROOT   持久化根目录，默认 /mnt/workspace
  MANGA_PERSIST_SUB    根目录下的子目录名，默认 manga
                       （即数据落在 /mnt/workspace/manga 下）

验证是否生效：启动日志出现「[manga-persist] 已启用」即为持久化模式。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def _flag(name: str, default: str = "") -> str:
    # 用 key 是否存在区分「未设置」与「显式设为空」：后者对 MANGA_PERSIST_SUB
    # 有意义（空 = 不建子目录，直接用持久化根）。
    return os.environ.get(name, default).strip()


_DISABLED = _flag("MANGA_PERSIST").lower() in {"0", "false", "no", "off"}
# ROOT 显式设为空时退回默认值；SUB 设为空则保留空（直接用根）。
_ROOT = Path(_flag("MANGA_PERSIST_ROOT", "/mnt/workspace") or "/mnt/workspace").expanduser()
_SUB = _flag("MANGA_PERSIST_SUB", "manga").strip("/")
BASE = (_ROOT / _SUB) if _SUB else _ROOT

ENABLED = False
REASON = ""

# 需要重定向的环境变量 -> 持久化目录。OLLAMA_MODELS 供同容器内的 ollama 读取，
# 即便当前没用 ollama 也一并设好，避免以后切换引擎时模型落在非持久盘。
_REDIRECT = {
    "MANGA_OUT": BASE / "outputs",
    "MANGA_OCR_MODELS": BASE / "models",
    "MANGA_TRANSLATE_MODELS": BASE / "models" / "nllb",
    "MANGA_V3_MODEL_DIR": BASE / "models" / "v3",
    "OLLAMA_MODELS": BASE / "ollama" / "models",
}

if _DISABLED:
    REASON = "MANGA_PERSIST 显式关闭"
elif not _ROOT.is_dir():
    REASON = f"持久化根不存在：{_ROOT}"
elif not os.access(str(_ROOT), os.W_OK):
    REASON = f"持久化根不可写：{_ROOT}"
else:
    ENABLED = True
    for key, path in _REDIRECT.items():
        # 强制覆盖：魔塔场景目的就是全量持久化，覆盖掉 Dockerfile 的硬编码路径。
        os.environ[key] = str(path)
        path.mkdir(parents=True, exist_ok=True)
    print(
        f"[manga-persist] 已启用，数据与模型保存在 {BASE}（重启后保留）",
        flush=True,
    )

if not ENABLED:
    # 只在明确处于魔塔环境（设置了 NODE_COLAB / MODELSCOPE 之类）时提示，
    # 本地开发保持安静，避免每次启动都刷一行。
    if os.environ.get("MODELSCOPE") or _DISABLED:
        print(f"[manga-persist] 未启用（{REASON}），使用默认路径", flush=True)
