"""生成交付用的「原文 vs 译文」对比图。

挑几页有代表性的，每页按同一宽度缩放后并排：原图在左、译文在右。
纯缩略图看不出抹字质量，所以局部放大另外单独出（见 audit_cmp.py）。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, r"D:/workbuddy/club-download")

from PIL import Image  # noqa: E402

ROOT = Path(r"C:/Users/wx/Downloads/Manga18/Secret Class/Chapter 317")
OUT = Path(r"D:/workbuddy/club-download/翻译效果对比_第317章.png")
PAGES = ["001.jpg", "005.jpg", "010.jpg", "015.jpg", "020.jpg", "027.jpg"]
COL_W = 300
GAP = 10


def main() -> int:
    tiles = []
    for name in PAGES:
        with Image.open(ROOT / name) as a, Image.open(ROOT / "_zh" / name) as b:
            pair = []
            for im in (a, b):
                rgb = im.convert("RGB")
                w, h = rgb.size
                pair.append(rgb.resize((COL_W, int(h * COL_W / w)), Image.LANCZOS))
        tiles.append(pair)

    max_h = max(max(p[0].size[1], p[1].size[1]) for p in tiles)
    tile_w = 2 * COL_W + GAP
    sheet = Image.new(
        "RGB",
        (tile_w * len(tiles) + GAP * (len(tiles) - 1), max_h),
        (255, 255, 255))
    x = 0
    for orig, out in tiles:
        sheet.paste(orig, (x, 0))
        sheet.paste(out, (x + COL_W + GAP, 0))
        x += tile_w + GAP
    sheet.save(OUT)
    print(OUT, sheet.size)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
