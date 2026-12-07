"""打印 PaddleOCR-VL 原始返回的字段树（找有没有我们没用上的更细的框）。

动机：它把整页判成 `image` 时我们只能丢掉，但『丢了整页就对白全漏』。
如果原始返回里还有一套更细的行框（比如 PP-OCR 的 overall_ocr_res），
那就可以直接拿那套框去抹字，既保住召回又保住 VLM 的文本质量。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

p = Path(sys.argv[1] if len(sys.argv) > 1 else "paddle_raw.json")
d = json.loads(p.read_text(encoding="utf-8"))

# 直接由 Python 写文件：Windows PowerShell 的 `>` 重定向会写成 UTF-16，
# 下游按 UTF-8 读会当成二进制文件。
_OUT = open("tree.txt", "w", encoding="utf-8")


def emit(line: str) -> None:
    print(line)
    _OUT.write(line + "\n")


def walk(o, depth=0, maxd=5):
    if depth > maxd:
        return
    if isinstance(o, dict):
        for k, v in o.items():
            t = type(v).__name__
            extra = f"  len={len(v)}" if isinstance(v, (list, dict, str)) else f"  ={v!r}"[:40]
            emit("  " * depth + f"{k}  <{t}>{extra}")
            if isinstance(v, (dict, list)):
                walk(v, depth + 1, maxd)
    elif isinstance(o, list):
        if not o:
            emit("  " * depth + "[]")
            return
        emit("  " * depth + f"[0] of {len(o)}")
        walk(o[0], depth + 1, maxd)


emit(f"file: {p}  top: {type(d).__name__}")
walk(d)
_OUT.close()
