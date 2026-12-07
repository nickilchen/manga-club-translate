"""交付用细节图：原生分辨率下的「原文 | 译文」局部对照。

缩略图看不出抹字干不干净，所以挑三处典型场景按原分辨率并排：
  1. 白气泡里的长句（第 027 页）
  2. 画面上直接压的拟声词（第 001 页）—— 走「只抹笔画」路径
  3. 气泡对白 + 网点背景（第 010 页）
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, r"D:/workbuddy/club-download")

from PIL import Image, ImageDraw  # noqa: E402

ROOT = Path(r"C:/Users/wx/Downloads/Manga18/Secret Class/Chapter 317")
OUT = Path(r"D:/workbuddy/club-download/翻译效果细节_第317章.png")
GAP = 12

# (页, 裁切 y 起点, 裁切 y 终点, 说明)
CROPS = [
    ("027.jpg", 3600, 4300, "白气泡长句"),
    ("001.jpg", 1540, 1920, "画面上直接压的拟声词"),
    ("010.jpg", 1400, 1800, "气泡对白（网点背景）"),
]


def main() -> int:
    rows = []
    for name, y0, y1, note in CROPS:
        with Image.open(ROOT / name) as a, Image.open(ROOT / "_zh" / name) as b:
            w, h = a.size
            y0c, y1c = max(0, y0), min(h, y1)
            pair = [im.convert("RGB").crop((0, y0c, w, y1c)) for im in (a, b)]
        rows.append((note, pair))

    cw = rows[0][1][0].size[0]
    row_w = cw * 2 + GAP
    heights = [p[0].size[1] for _, p in rows]
    sheet_h = sum(heights) + GAP * len(rows)
    sheet = Image.new("RGB", (row_w, sheet_h), (255, 255, 255))
    y = 0
    for (note, (orig, out)), hh in zip(rows, heights):
        sheet.paste(orig, (0, y))
        sheet.paste(out, (cw + GAP, y))
        ImageDraw.Draw(sheet).line((0, y + hh + GAP // 2, row_w, y + hh + GAP // 2),
                                   fill=(220, 220, 220), width=1)
        y += hh + GAP
    sheet.save(OUT)
    print(OUT, sheet.size)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
