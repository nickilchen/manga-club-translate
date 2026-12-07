"""把「两引擎判定不一致」的页面裁成三联对照：原图 | ocr 产物 | paddle 产物。

只看数字（80 vs 48）判不出谁对 —— 得回到原图看那块地方究竟有没有字。
裁剪范围取 ocr 块框的并集外扩，这样两张产物的差异刚好都在画面里。

用法：
  python cmp_engines_view.py            # 默认看 paddle 归零的 6 页
  python cmp_engines_view.py 002.jpg 008.jpg
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, r"D:/workbuddy/club-download")

from PIL import Image  # noqa: E402

OCR = Path(r"C:/Users/wx/Downloads/Manga18/Secret Class/Chapter 317")
PD = Path(r"D:/workbuddy/club-download/debug/ch317_paddle/Chapter 317")
OUT = Path(r"D:/workbuddy/club-download/debug/cmp_engines")
DEFAULT = ["002.jpg", "003.jpg", "008.jpg", "016.jpg", "019.jpg", "020.jpg"]


def main() -> int:
    names = sys.argv[1:] or DEFAULT
    if not names[0].endswith(".jpg"):
        names = [f"{n}.jpg" for n in names]
    OUT.mkdir(parents=True, exist_ok=True)

    a = json.loads((OCR / "译文.json").read_text(encoding="utf-8"))
    aby = {p["file"]: p for p in a["pages"]}

    for name in names:
        pg = aby.get(name) or {}
        with Image.open(OCR / name) as im:
            orig = im.convert("RGB")
        with Image.open(OCR / "_zh" / name) as im:
            ocr_out = im.convert("RGB")
        with Image.open(PD / "_zh" / name) as im:
            pd_out = im.convert("RGB")

        w, h = orig.size
        boxes = [b["box"] for b in (pg.get("blocks") or [])]
        if boxes:
            y0 = max(0, min(b[1] for b in boxes) - 80)
            y1 = min(h, max(b[3] for b in boxes) + 80)
            x0 = max(0, min(b[0] for b in boxes) - 60)
            x1 = min(w, max(b[2] for b in boxes) + 60)
        else:
            x0, y0, x1, y1 = 0, 0, w, min(h, 1600)

        # 太高的裁片按最大高度切段，避免一张图几千像素高看不清
        seg_h = 1500
        segs = [(yy, min(y1, yy + seg_h)) for yy in range(y0, y1, seg_h)] or [(y0, y1)]
        for k, (sy0, sy1) in enumerate(segs):
            crops = [im.crop((x0, sy0, x1, sy1)) for im in (orig, ocr_out, pd_out)]
            cw, ch = crops[0].size
            scale = min(1.0, 620 / max(1, ch))
            if scale < 1.0:
                crops = [c.resize((int(cw * scale), int(ch * scale)), Image.LANCZOS)
                         for c in crops]
            cw, ch = crops[0].size
            gap = 12
            strip = Image.new("RGB", (cw * 3 + gap * 2, ch + 26), (255, 255, 255))
            from PIL import ImageDraw
            d = ImageDraw.Draw(strip)
            for i, (lab, c) in enumerate(zip(("原图", "ocr", "paddle"), crops)):
                strip.paste(c, (i * (cw + gap), 26))
                d.text((i * (cw + gap) + 4, 6), lab, fill=(0, 0, 0))
            p = OUT / f"{name.split('.')[0]}_seg{k}.png"
            strip.save(p)
            print(f"{name} 段{k}: 原图区 x{x0}~{x1} y{sy0}~{sy1}  -> {p}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
