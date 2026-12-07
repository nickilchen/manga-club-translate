"""对第 317 章最终产物做客观质检：文字框之外被改动的像素占比。

为什么要量这个：抹字链路的启发式一旦失控，就会把画面结构（整宽灰底、竖线、
人物轮廓）当成"笔画"涂掉。这类错误在缩略图上看不出来，但像素一量就现形。
先用 JSON 里的文字框做出"允许落笔"的区域，再看区域外改了多少。

注意 JPG 是有损的：重存一遍整幅画面几乎所有像素都会动几个灰阶，
所以必须先过一道噪声阈值，否则量出来的全是编码噪声（踩过这个坑）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, r"D:/workbuddy/club-download")

from PIL import Image, ImageChops, ImageDraw, ImageFilter  # noqa: E402

ROOT = Path(sys.argv[1] if len(sys.argv) > 1 else r"D:/workbuddy/club-download/debug/ch317_paddle/Chapter 317")
NOISE = 24          # 灰阶差小于这个值算编码噪声，不算改动
GROW = 0.35         # 文字框外扩比例，作为"允许落笔"的近似


def audit() -> int:
    data = json.loads((ROOT / "译文.json").read_text(encoding="utf-8"))
    worst = []
    total_out = 0
    total_px = 0

    for pg in data["pages"]:
        name = pg["file"]
        src = ROOT / name
        dst = ROOT / "_zh" / name
        if not src.is_file() or not dst.is_file():
            print(f"  跳过 {name}（缺文件）")
            continue

        with Image.open(src) as a, Image.open(dst) as b:
            orig = a.convert("RGB")
            out = b.convert("RGB")
            if orig.size != out.size:
                print(f"  {name}: 尺寸不一致 {orig.size} -> {out.size}，跳过")
                continue
            w, h = orig.size

            diff = ImageChops.difference(orig, out).convert("L")
            changed = diff.point(lambda v: 255 if v > NOISE else 0)

            # 允许落笔区 = 各文字框外扩后的并集
            allowed = Image.new("L", (w, h), 0)
            dr = ImageDraw.Draw(allowed)
            for blk in pg.get("blocks") or []:
                x0, y0, x1, y1 = blk["box"]
                pw, ph = int((x1 - x0) * GROW) + 4, int((y1 - y0) * GROW) + 4
                dr.rectangle((max(0, x0 - pw), max(0, y0 - ph),
                              min(w - 1, x1 + pw), min(h - 1, y1 + ph)), fill=255)

            outside = ImageChops.multiply(changed, ImageChops.invert(allowed))
            n_out = sum(1 for v in outside.tobytes() if v)
            n_all = sum(1 for v in changed.tobytes() if v)
            total_out += n_out
            total_px += w * h
            worst.append((n_out / max(1, w * h), n_out, n_all, name))

    worst.sort(reverse=True)
    print(f"{'页':<10}{'框外改动':>10}{'占比':>10}{'总改动':>10}")
    for ratio, n_out, n_all, name in worst[:8]:
        flag = "  <== 需检查" if ratio > 0.002 else ""
        print(f"{name:<10}{n_out:>10}{ratio * 100:>9.3f}%{n_all:>10}{flag}")
    print(f"\n全章框外改动合计 {total_out} px / {total_px} px "
          f"= {total_out / max(1, total_px) * 100:.4f}%")
    return 0 if total_out / max(1, total_px) < 0.0005 else 1


if __name__ == "__main__":
    raise SystemExit(audit())
