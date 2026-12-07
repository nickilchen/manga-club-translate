"""局部对照：原图 | 译文 | 原图上画出 OCR 文字框（青框）。

用来判断"框外改动"到底是抹错了画面，还是中文字正常溢出。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, r"D:/workbuddy/club-download")

from PIL import Image, ImageDraw  # noqa: E402

ROOT = Path(r"C:/Users/wx/Downloads/Manga18/Secret Class/Chapter 317")
OUT = Path(r"D:/workbuddy/club-download/debug/ch317")


def main() -> int:
    name = sys.argv[1]
    y0, y1 = int(sys.argv[2]), int(sys.argv[3])
    data = json.loads((ROOT / "译文.json").read_text(encoding="utf-8"))
    pg = next(p for p in data["pages"] if p["file"] == name)

    with Image.open(ROOT / name) as a, Image.open(ROOT / "_zh" / name) as b:
        orig, out = a.convert("RGB"), b.convert("RGB")
        w, h = orig.size
        y0, y1 = max(0, y0), min(h, y1)

        marked = orig.copy()
        dr = ImageDraw.Draw(marked)
        for blk in pg.get("blocks") or []:
            x0, by0, x1, by1 = blk["box"]
            if by1 < y0 or by0 > y1:
                continue
            dr.rectangle((x0, by0, x1, by1), outline=(0, 200, 200), width=2)

        crop = lambda im: im.crop((0, y0, w, y1))  # noqa: E731
        cw, ch = w, y1 - y0
        strip = Image.new("RGB", (cw * 3 + 24, ch), (255, 255, 255))
        for i, im in enumerate((crop(orig), crop(out), crop(marked))):
            strip.paste(im, (i * (cw + 12), 0))
        path = OUT / f"{name.split('.')[0]}_cmp_{y0}_{y1}.png"
        strip.save(path)
        print(path, strip.size)
        # 单张竖版（便于逐段看）
        crop(orig).save(OUT / f"{name.split('.')[0]}_seg{y0}_orig.png")
        crop(out).save(OUT / f"{name.split('.')[0]}_seg{y0}_out.png")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
