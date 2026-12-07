"""把「原文 vs 嵌字后」的同一块区域上下拼成一张对比图，用于目视检查。

为什么必须有这个东西：断言只能证明「像素变了」，证明不了「好不好看」。
水印碎片那种 bug（`MANGA` 被译成「漫画」糊在水印上）在日志和数据里全都正常，
只有看图才发现 —— 擦了一半再贴中文，比完全不擦还难看。

用法：
    python debug/vis_crop.py <原图> <嵌字后> <x0,y0,x1,y1> <输出.png> [放大倍数]
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from PIL import Image, ImageDraw   # noqa: E402


def main() -> int:
    if len(sys.argv) < 5:
        print(__doc__)
        return 2
    src, dst, out = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[4])
    x0, y0, x1, y1 = (int(v) for v in sys.argv[3].split(","))
    scale = float(sys.argv[5]) if len(sys.argv) > 5 else 1.0

    a, b = Image.open(src).convert("RGB"), Image.open(dst).convert("RGB")
    if a.size != b.size:
        raise SystemExit(f"尺寸不一致：{a.size} vs {b.size}")
    box = (x0, y0, x1, y1)
    ca, cb = a.crop(box), b.crop(box)
    w, h = ca.size

    pad, bar = 8, 4
    canvas = Image.new("RGB", (w, h * 2 + pad * 2 + bar), (255, 255, 255))
    canvas.paste(ca, (0, pad))
    canvas.paste(cb, (0, pad + h + pad + bar))
    d = ImageDraw.Draw(canvas)
    d.rectangle([0, pad + h + pad // 2, w, pad + h + pad // 2 + bar], fill=(220, 40, 40))
    if scale != 1.0:
        canvas = canvas.resize((int(w * scale), int(canvas.height * scale)),
                               Image.LANCZOS)
    canvas.save(out)
    print(f"{out} {canvas.size}（上=原文，下=嵌字后，红条分隔）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
