"""只看抹字本身（不叠新字），确认框内原文确实被擦干净。"""
import json
import sys
from pathlib import Path

sys.path.insert(0, r"D:/workbuddy/club-download")
import manga18_translate as T
from PIL import Image, ImageChops, ImageDraw

ROOT = Path(r"C:/Users/wx/Downloads/Manga18/Secret Class/Chapter 317")
OUT = Path(r"D:/workbuddy/club-download/debug/ch317")
OUT.mkdir(parents=True, exist_ok=True)
meta = json.loads((ROOT / "译文.json").read_text(encoding="utf-8"))
OPT = T.RenderOptions()
fonts = T.FontBook(T.find_cjk_font())


def dark(img):
    return img.convert("L").point(lambda v: 255 if v < 96 else 0)


for page in meta["pages"]:
    for b in page["blocks"]:
        src = ROOT / page["file"]
        box = tuple(b["box"])
        with Image.open(src) as im:
            orig = im.convert("RGB")
        probe = orig.copy()
        hit = T._try_erase(probe, box, OPT, lambda m: None)
        x0, y0, x1, y1 = box
        before = sum(1 for v in dark(orig).crop(box).tobytes() if v)
        after = sum(1 for v in dark(probe).crop(box).tobytes() if v)
        # 抹字结果落笔范围
        d = ImageChops.difference(orig, probe).convert("L").point(
            lambda v: 255 if v > 24 else 0)
        print(f"{page['file']} 框 {box}  原文笔画 {before} → 残留 {after} "
              f"({after / max(1, before) * 100:.1f}%)  落笔命中={bool(hit)}  "
              f"落笔范围={d.getbbox()}")

        # 导出「原图 vs 抹字后」并排裁图，肉眼复核
        gx = max(60, int((x1 - x0) * 0.5))
        gy = max(40, int((y1 - y0) * 0.8))
        crop = (max(0, x0 - gx), max(0, y0 - gy), min(orig.size[0], x1 + gx),
                min(orig.size[1], y1 + gy))
        a = orig.crop(crop)
        c = probe.crop(crop)
        pair = Image.new("RGB", (a.width * 2 + 12, a.height), (255, 0, 255))
        pair.paste(a, (0, 0))
        pair.paste(c, (a.width + 12, 0))
        dst = OUT / (page["file"].replace(".jpg", "") + "_erase_pair.png")
        pair.save(dst)
        print(f"          对比图 → {dst}")
