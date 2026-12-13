#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从 src/version.py 生成 Windows 版本资源文件 version_info.txt，供 PyInstaller 用。

版本号单一来源就是 src/version.py；CI 打 tag 时先 run set_version.py 再跑本脚本，
所以 exe 右键「属性 → 详细信息」里显示的版本和界面、标题栏完全一致。
"""
from __future__ import annotations

import sys
from pathlib import Path

# 与 set_version.py 同理：Windows 控制台默认 cp1252，避免 print 中文时 CI 崩溃。
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="backslashreplace")

SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))
import version  # noqa: E402

OUT = Path(__file__).resolve().parent / "version_info.txt"

TEMPLATE = """# UTF-8
# 由 make_version_info.py 从 src/version.py 自动生成，勿手改。
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={filevers},
    prodvers={prodvers},
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable(
        u'040904B0',
        [StringStruct(u'CompanyName', u'{app}'),
         StringStruct(u'FileDescription', u'{app} - 一键汉化桌面版'),
         StringStruct(u'FileVersion', u'{version}.0'),
         StringStruct(u'InternalName', u'MangaClub'),
         StringStruct(u'LegalCopyright', u'{app}'),
         StringStruct(u'OriginalFilename', u'MangaClub.exe'),
         StringStruct(u'ProductName', u'{app}'),
         StringStruct(u'ProductVersion', u'{version}')])
    ]),
    VarFileInfo([VarStruct(u'Translation', [1033, 1200])])
  ]
)
"""


def render(v: str = version.VERSION) -> str:
    tup = version.version_tuple(v)
    return TEMPLATE.format(
        filevers=tup,
        prodvers=tup,
        app=version.APP_NAME,
        version=v,
    )


def main() -> int:
    text = render()
    OUT.write_text(text, encoding="utf-8")
    print("generated %s (version %s)" % (OUT, version.VERSION))
    return 0


if __name__ == "__main__":
    sys.exit(main())
