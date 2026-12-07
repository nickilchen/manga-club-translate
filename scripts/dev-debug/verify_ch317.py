"""在真实的第 317 章页面上 A/B 对比抹字改动量：老输出（_zh） vs 修好之后。

判据：与**原图**相比，文字框（外扩 20%）之外的像素被改动了多少。
JPEG 重编码会让每个像素都动一点点，所以按差值 > 24 才算「真的改了」。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, r"D:/workbuddy/club-download")
import manga18_translate as T
from PIL import Image, ImageChops, ImageDraw

ROOT = Path(r"C:/Users/wx/Downloads/Manga18/Secret Class/Chapter 317")
meta = json.loads((ROOT / "译文.json").read_text(encoding="utf-8"))
OPT = T.RenderOptions()
fonts = T.FontBook(find_cjk_font()) if False else T.FontBook(T.find_cjk_font())
NOISE = 24


def damage(orig: Image.Image, out: Image.Image, box, pad=0.20):
    """返回 (框外改动, 框内改动, 全部改动, 框外改动包围盒)"""
    w, h = orig.size
    x0, y0, x1, y1 = box
    bw, bh = x1 - x0, y1 - y0
    ar = (max(0, x0 - int(bw * pad)), max(0, y0 - int(bh * pad)),
          min(w, x1 + int(bw * pad)), min(h, y1 + int(bh * pad)))
    d = ImageChops.difference(orig.convert("RGB"), out.convert("RGB")).convert("L")
    d = d.point(lambda v: 255 if v > NOISE else 0)
    keep = Image.new("L", (w, h), 255)
    ImageDraw.Draw(keep).rectangle(ar, fill=0)
    outside_img = ImageChops.multiply(d, keep)
    outside = sum(1 for v in outside_img.tobytes() if v)
    total = sum(1 for v in d.tobytes() if v)
    return outside, total - outside, total, outside_img.getbbox()


def dark(img):
    return img.convert("L").point(lambda v: 255 if v < 96 else 0)


print(f"判据：与原件差值 > {NOISE} 的像素；「框外」= 文字框外扩 20% 之外")
print()
for page in meta["pages"]:
    if not page["blocks"]:
        continue
    src = ROOT / page["file"]
    oldp = ROOT / "_zh" / page["file"]
    with Image.open(src) as im:
        orig = im.convert("RGB")

    blocks = [T.Block(box=tuple(b["box"]), text=b["text"], zh=b["zh"],
                      kind=b.get("kind", "bubble")) for b in page["blocks"]]
    tmp = Path(r"D:/workbuddy/club-download/debug/ch317") / ("new_" + page["file"])
    tmp.parent.mkdir(parents=True, exist_ok=True)
    logs = []
    T.render_page(src, blocks, fonts, dst=tmp, opt=OPT, log=logs.append)
    with Image.open(tmp) as im:
        newimg = im.convert("RGB")

    box = tuple(page["blocks"][0]["box"])
    print(f"=== {page['file']}  {orig.size[0]}x{orig.size[1]}  框 {box} ===")
    for m in logs:
        print("     ", m.strip())

    def dark_inside(im):
        x0, y0, x1, y1 = box
        return sum(1 for v in dark(im).crop((x0, y0, x1, y1)).tobytes() if v)

    bo = dark_inside(orig)
    if oldp.is_file():
        with Image.open(oldp) as im:
            oldimg = im.convert("RGB")
        o, i, t, bb = damage(orig, oldimg, box)
        print(f"  老版  框外改动 {o:>6}   框内改动 {i:>6}   框内深色 {bo} → {dark_inside(oldimg)}")
    else:
        print("  老版  缺失")
        bb = None
    o2, i2, t2, bb2 = damage(orig, newimg, box)
    print(f"  新版  框外改动 {o2:>6}   框内改动 {i2:>6}   框内深色 {bo} → {dark_inside(newimg)}")
    if bb:
        print(f"        老版框外改动范围 {bb}")
    if bb2:
        print(f"        新版框外改动范围 {bb2}")
    print()
