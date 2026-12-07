"""把「框外改动」画出来看：红色 = 框外被改动的像素。

比例数字只能说明"有多少"，说明不了"是什么"。所以把改动叠回原图上，
人眼扫一遍就知道是「真把画面结构抹了」还是「中文字比英文长、正常溢出框外」。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, r"D:/workbuddy/club-download")

from PIL import Image, ImageChops, ImageDraw  # noqa: E402

ROOT = Path(r"C:/Users/wx/Downloads/Manga18/Secret Class/Chapter 317")
OUT = Path(r"D:/workbuddy/club-download/debug/ch317")
NOISE, GROW = 24, 0.35
TARGETS = sys.argv[1:] or ["027.jpg", "008.jpg"]


def main() -> int:
    data = json.loads((ROOT / "译文.json").read_text(encoding="utf-8"))
    by_name = {p["file"]: p for p in data["pages"]}
    OUT.mkdir(parents=True, exist_ok=True)

    for name in TARGETS:
        pg = by_name.get(name)
        if pg is None:
            print(f"{name}: JSON 里没有")
            continue
        with Image.open(ROOT / name) as a, Image.open(ROOT / "_zh" / name) as b:
            orig, out = a.convert("RGB"), b.convert("RGB")
            w, h = orig.size
            changed = ImageChops.difference(orig, out).convert("L").point(
                lambda v: 255 if v > NOISE else 0)

            allowed = Image.new("L", (w, h), 0)
            dr = ImageDraw.Draw(allowed)
            for blk in pg.get("blocks") or []:
                x0, y0, x1, y1 = blk["box"]
                pw, ph = int((x1 - x0) * GROW) + 4, int((y1 - y0) * GROW) + 4
                dr.rectangle((max(0, x0 - pw), max(0, y0 - ph),
                              min(w - 1, x1 + pw), min(h - 1, y1 + ph)), fill=255)
            outside = ImageChops.multiply(changed, ImageChops.invert(allowed))
            bb = outside.getbbox()
            print(f"{name}  尺寸 {w}x{h}  框外改动 bbox={bb}  "
                  f"像素 {sum(1 for v in outside.tobytes() if v)}")

            # 三段并排：原图 / 译文 / 框外改动标红（用原图打底更直观）
            marked = orig.copy()
            red = Image.new("RGB", (w, h), (255, 0, 0))
            marked.paste(red, (0, 0), outside)
            strip = Image.new("RGB", (w * 3 + 24, h), (255, 255, 255))
            for i, im in enumerate((orig, out, marked)):
                strip.paste(im, (i * (w + 12), 0))
            path = OUT / f"{name.split('.')[0]}_audit.png"
            strip.save(path)
            print(f"  -> {path}")

            if bb:
                pad = 40
                for tag, im in (("orig", orig), ("mark", marked)):
                    box = (max(0, bb[0] - pad), max(0, bb[1] - pad),
                           min(w, bb[2] + pad), min(h, bb[3] + pad))
                    im.crop(box).save(OUT / f"{name.split('.')[0]}_zoom_{tag}.png")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
