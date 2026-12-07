"""实验：把 max_mad 收紧后，008 页那个粉色爆炸气泡会被判成什么，结果好不好。

结论必须靠图说话 —— 只把 mad 阈值改成 20 然后看"不报错了"是没有意义的，
要确认它退到了「只抹笔画」，画面纹理和气泡轮廓都留住。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, r"D:/workbuddy/club-download")

from PIL import Image, ImageDraw  # noqa: E402

import manga18_translate as T  # noqa: E402

ROOT = Path(r"C:/Users/wx/Downloads/Manga18/Secret Class/Chapter 317")
OUT = Path(r"D:/workbuddy/club-download/debug/ch317")
BOXES = {
    "008.jpg": (250, 2721, 579, 2808),
    "012.jpg": None,
    "027.jpg": (248, 4671, 414, 4718),
}


def render(im, box, opt):
    """只抹字，不嵌字，方便看抹的效果。"""
    work = im.copy()
    hit = T._try_erase(work, box, opt, lambda m: None)
    return work, hit


def main() -> int:
    mad = float(sys.argv[1]) if len(sys.argv) > 1 else 20.0
    name = sys.argv[2] if len(sys.argv) > 2 else "008.jpg"
    box = BOXES.get(name)
    if box is None:
        print("没配 box")
        return 2

    with Image.open(ROOT / name) as im:
        rgb = im.convert("RGB")
    w, h = rgb.size

    panels = []
    for tag, m in (("mad=26（现状）", 26.0), (f"mad={mad:g}（收紧）", mad)):
        opt = T.RenderOptions()
        opt.max_mad = m
        out, hit = render(rgb, box, opt)
        print(f"{tag}: 落笔={hit}")
        panels.append((tag, out))

    x0, y0, x1, y1 = box
    pad = 90
    y0, y1 = max(0, y0 - pad), min(h, y1 + pad)
    crop = lambda im: im.crop((0, y0, w, y1))  # noqa: E731
    cw, ch = w, y1 - y0
    strip = Image.new("RGB", (cw * 3 + 24, ch), (255, 255, 255))
    marked = rgb.copy()
    ImageDraw.Draw(marked).rectangle(box, outline=(0, 200, 200), width=2)
    for i, im in enumerate((crop(rgb), crop(marked), crop(panels[0][1]),
                            crop(panels[1][1]))):
        strip.paste(im, ((i % 4) * (cw + 12) if i < 4 else 0, 0))
    # 四张横排太宽，改成两行：原图 / 框 → 现状 / 收紧
    strip = Image.new("RGB", (cw * 2 + 12, ch * 2 + 12), (255, 255, 255))
    strip.paste(crop(rgb), (0, 0))
    strip.paste(crop(marked), (cw + 12, 0))
    strip.paste(crop(panels[0][1]), (0, ch + 12))
    strip.paste(crop(panels[1][1]), (cw + 12, ch + 12))
    path = OUT / f"{name.split('.')[0]}_mad_cmp.png"
    strip.save(path)
    print("->", path, strip.size)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
