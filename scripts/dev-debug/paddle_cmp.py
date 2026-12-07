# -*- coding: utf-8 -*-
"""PaddleOCR-VL 引擎的嵌字效果对照：把每页的块区域裁出来，原图 | 译文并排。"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from PIL import Image, ImageDraw  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "debug" / "e2e_paddle" / "Chapter 317"
OUT = ROOT / "debug" / "ch317"


def main():
    d = json.loads((SRC / "译文.json").read_text(encoding="utf-8"))
    for pg in d["pages"]:
        name = pg["file"]
        blocks = pg["blocks"]
        if not blocks:
            continue
        boxes = [b["box"] for b in blocks]
        x0 = min(b[0] for b in boxes)
        y0 = min(b[1] for b in boxes)
        x1 = max(b[2] for b in boxes)
        y1 = max(b[3] for b in boxes)
        m = 30
        with Image.open(SRC / name) as im:
            a = im.convert("RGB")
        b = Image.open(SRC / "_zh" / name).convert("RGB")
        w, h = a.size
        box = (max(0, x0 - m), max(0, y0 - m), min(w, x1 + m), min(h, y1 + m))
        ca, cb = a.crop(box), b.crop(box)
        cw, ch = ca.size
        # 太高就等比缩到宽 640（并排两栏）
        scale = min(1.0, 640 / max(1, cw))
        if scale < 1.0:
            ca = ca.resize((int(cw * scale), int(ch * scale)), Image.LANCZOS)
            cb = cb.resize((int(cw * scale), int(ch * scale)), Image.LANCZOS)
        cw, ch = ca.size
        canvas = Image.new("RGB", (cw * 2 + 12, ch + 26), (255, 255, 255))
        canvas.paste(ca, (0, 26))
        canvas.paste(cb, (cw + 12, 26))
        dr = ImageDraw.Draw(canvas)
        dr.text((6, 8), f"{name}  原图", fill=(20, 20, 20))
        dr.text((cw + 18, 8), f"{name}  PaddleOCR-VL 译文", fill=(200, 0, 0))
        out = OUT / f"paddle_cmp_{name}"
        canvas.save(out, quality=90)
        print("写好", out, canvas.size)


if __name__ == "__main__":
    main()
