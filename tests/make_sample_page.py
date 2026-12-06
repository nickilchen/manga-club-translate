# -*- coding: utf-8 -*-
"""生成一张仿真的漫画页，用来目视检查嵌字效果（测试夹具，不参与主流程）。

刻意复刻真实漫画的几种难处理情况：
  · 椭圆形气泡（不是矩形，硬填矩形会很丑）
  · 黑色旁白框（浅色文字压在深色底上）
  · 大号拟声词直接压在画面上，没有气泡
  · 竖长条框（逼出窄框自动竖排）
"""
from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent


def _font(size: int, bold: bool = True):
    for name in (("ariblk.ttf", "arialbd.ttf", "arial.ttf") if bold else ("arial.ttf",)):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def build(width: int = 760, height: int = 1120) -> Image.Image:
    im = Image.new("RGB", (width, height), (250, 249, 246))
    d = ImageDraw.Draw(im)

    # ---- 背景「画面」：一堆灰阶色块，模拟网点/线条 ----
    for i in range(0, width, 26):
        d.line((i, 0, i - 300, height), fill=(232, 231, 228), width=1)
    d.ellipse((470, 60, 720, 300), fill=(210, 208, 204))
    d.polygon([(60, 900), (300, 700), (520, 980), (140, 1080)], fill=(224, 222, 218))
    d.rectangle((40, 520, 720, 540), fill=(180, 178, 174))

    # ---- 面板边框 ----
    d.rectangle((30, 40, 730, 460), outline=(30, 30, 30), width=4)
    d.rectangle((30, 490, 730, 1090), outline=(30, 30, 30), width=4)

    # ---- 气泡 1：椭圆，普通对话 ----
    d.ellipse((90, 90, 660, 300), fill=(255, 255, 255), outline=(25, 25, 25), width=3)
    d.polygon([(300, 290), (330, 350), (390, 292)], fill=(255, 255, 255),
              outline=(25, 25, 25))
    d.line([(303, 292), (330, 350)], fill=(255, 255, 255), width=4)
    d.line([(330, 350), (388, 293)], fill=(25, 25, 25), width=3)
    f1 = _font(38)
    d.multiline_text((150, 140), "I can't believe\nyou did that!", font=f1,
                     fill=(18, 18, 18), spacing=10, align="center")

    # ---- 气泡 2：黑色旁白框，浅色字（文字要留在框内，否则就是夹具失真） ----
    # 注意字号：这行字在 28px 时会宽到 713px，越过黑框右边界（700），
    # 那样「越界部分」会被正确地判成框外内容而不被抹除，看着像 bug 其实是夹具问题。
    d.rectangle((70, 540, 700, 660), fill=(22, 22, 22))
    f2 = _font(26)
    d.text((112, 582), "The next morning, everything changed.", font=f2, fill=(243, 243, 243))

    # ---- 拟声词：直接压在画面上，无气泡 ----
    f3 = _font(72)
    d.text((430, 800), "BANG!", font=f3, fill=(200, 30, 30))

    # ---- 竖长框：逼出窄框竖排 ----
    d.rectangle((60, 740, 190, 1050), fill=(255, 255, 255), outline=(25, 25, 25), width=3)
    f4 = _font(28)
    d.text((80, 790), "Wait,\nwhat?!", font=f4, fill=(18, 18, 18), spacing=14)

    return im


if __name__ == "__main__":
    out = ROOT / "tests" / "sample_page.png"
    build().save(out)
    print("已生成", out)
