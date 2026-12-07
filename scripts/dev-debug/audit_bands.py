"""把 027 页的「框外改动」按行聚成带，再逐带做 原图|译文 对照。

audit_view_paddle 只给一个总 bbox（覆盖整页），看不出「改的是什么」。
这里把 mask 按行切成若干条带，每条带单独裁一张对照图，逐条用眼睛判断：
是中文比英文长、正常溢出到气泡白底上（无害），还是真把轮廓/画面抹了（有害）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, r"D:/workbuddy/club-download")

from PIL import Image, ImageChops, ImageDraw  # noqa: E402

ROOT = Path(r"D:/workbuddy/club-download/debug/ch317_paddle/Chapter 317")
OUT = Path(r"D:/workbuddy/club-download/debug/ch317_paddle")
NOISE, GROW = 24, 0.35
name = sys.argv[1] if len(sys.argv) > 1 else "027.jpg"


def bands(rows: list[int], gap: int = 24):
    out = []
    start = prev = rows[0]
    for r in rows[1:]:
        if r - prev > gap:
            out.append((start, prev))
            start = r
        prev = r
    out.append((start, prev))
    return out


def main() -> int:
    data = json.loads((ROOT / "译文.json").read_text(encoding="utf-8"))
    pg = next(p for p in data["pages"] if p["file"] == name)

    with Image.open(ROOT / name) as a, Image.open(ROOT / "_zh" / name) as b:
        orig, out = a.convert("RGB"), b.convert("RGB")
        w, h = orig.size
        mask = ImageChops.difference(orig, out).convert("L").point(
            lambda v: 255 if v > NOISE else 0)

        allowed = Image.new("L", (w, h), 0)
        dr = ImageDraw.Draw(allowed)
        boxes = []
        for blk in pg.get("blocks") or []:
            x0, y0, x1, y1 = blk["box"]
            pw, ph = int((x1 - x0) * GROW) + 4, int((y1 - y0) * GROW) + 4
            r = (max(0, x0 - pw), max(0, y0 - ph),
                 min(w - 1, x1 + pw), min(h - 1, y1 + ph))
            dr.rectangle(r, fill=255)
            boxes.append((x0, y0, x1, y1))
        outside = ImageChops.multiply(mask, ImageChops.invert(allowed))

        px = outside.load()
        rows = [y for y in range(h) if any(px[x, y] for x in range(w))]
        print(f"{name} {w}x{h}  文字框={boxes}")
        print(f"  框外改动行数 {len(rows)}")
        if not rows:
            return 0
        # x 范围也顺便报出来，判断落在左边/右边
        xs = [x for y in rows for x in range(w) if px[x, y]]
        print(f"  x 范围 {min(xs)}~{max(xs)}")

        for i, (y0, y1) in enumerate(bands(rows)):
            sub = outside.crop((0, y0, w, y1 + 1))
            bb = sub.getbbox()
            n = sum(1 for v in sub.tobytes() if v)
            x0, x1 = bb[0], bb[2]
            pad = 90
            c0, c1 = max(0, y0 - pad), min(h, y1 + 1 + pad)
            l0, l1 = max(0, x0 - pad), min(w, x1 + pad)
            print(f"  [带{i}] y {y0}~{y1}  x {x0}~{x1}  {n} px"
                  f"  -> 裁剪 y {c0}~{c1} x {l0}~{l1}")
            co = orig.crop((l0, c0, l1, c1))
            cu = out.crop((l0, c0, l1, c1))
            cm = orig.crop((l0, c0, l1, c1)).copy()
            red = Image.new("RGB", cm.size, (255, 0, 0))
            cm.paste(red, (0, 0), outside.crop((l0, c0, l1, c1)))
            cw, ch = co.size
            strip = Image.new("RGB", (cw * 3 + 20, ch), (255, 255, 255))
            for j, im in enumerate((co, cu, cm)):
                strip.paste(im, (j * (cw + 10), 0))
            p = OUT / f"{name.split('.')[0]}_band{i}.png"
            strip.save(p)
            print(f"        {p}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
