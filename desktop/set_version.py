#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CI 打包前调用：把 git tag 写回 src/version.py 的 VERSION。

用法：
    python set_version.py v1.2.0          # 从 tag 归一
    python set_version.py --file x.py v1.2.0

只改 VERSION = "..." 那一行，不碰文件其余内容。找不到或格式不对就报错退出。
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

# Windows runner 控制台默认 cp1252，打印中文会抛 UnicodeEncodeError 让 CI 失败。
# 强制 UTF-8，且对无法编码的字符降级为 backslashreplace，保证脚本永不因输出崩溃。
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="backslashreplace")

SRC = Path(__file__).resolve().parent.parent / "src" / "version.py"
LINE = re.compile(r'^(VERSION\s*=\s*)["\'][^"\']*["\']\s*$', re.M)


def set_version(path: Path, tag: str) -> str:
    sys.path.insert(0, str(path.parent))
    import version

    v = version.normalize(tag)
    text = path.read_text(encoding="utf-8")
    if not LINE.search(text):
        raise ValueError("VERSION = \"...\" line not found in %s" % path)
    new_text = LINE.sub(lambda m: m.group(1) + '"%s"' % v, text, count=1)
    path.write_text(new_text, encoding="utf-8")
    return v


def main(argv=None):
    p = argparse.ArgumentParser(description="把 tag 版本号写回 src/version.py")
    p.add_argument("tag", help="git tag，如 v1.2.0")
    p.add_argument("--file", default=str(SRC), help="version.py 路径")
    args = p.parse_args(argv)
    try:
        v = set_version(Path(args.file), args.tag)
    except (ValueError, OSError) as exc:
        print("✗ %s" % exc, file=sys.stderr)
        return 1
    print("version set to %s (%s)" % (v, args.file))
    return 0


if __name__ == "__main__":
    sys.exit(main())
