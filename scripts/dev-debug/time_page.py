"""量一下修完性能之后，单页渲染到底要多久。"""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, r"D:/workbuddy/club-download")
import manga18_translate as T
from PIL import Image

ROOT = Path(r"C:/Users/wx/Downloads/Manga18/Secret Class/Chapter 317")
OUT = Path(r"D:/workbuddy/club-download/debug/ch317")
OUT.mkdir(parents=True, exist_ok=True)
cache = json.loads((ROOT / ".translate_cache.json").read_text(encoding="utf-8"))

# 从缓存里取出每页的块（按图内容哈希，顺序无所谓，只要块对得上就行）
blocks_by_file = {}
for v in cache.values():
    for b in v.get("blocks", []):
        blocks_by_file.setdefault(len(blocks_by_file), []).append(b)

fonts = T.FontBook(T.find_cjk_font())
OPT = T.RenderOptions()

# 直接按文件名顺序跑，块从缓存里按 box 是否在图内筛
all_blocks = [b for v in cache.values() for b in v.get("blocks", [])]
print(f"缓存里共 {len(all_blocks)} 条译文")

total = 0.0
for p in sorted(ROOT.glob("*.jpg"))[:8]:
    with Image.open(p) as im:
        w, h = im.size
    blks = [T.Block(box=tuple(b["box"]), text=b["text"], zh=b["zh"],
                    kind=b.get("kind", "bubble"))
            for b in all_blocks if len(b["box"]) == 4]
    # 只保留落在这张图尺寸内的块（粗略去重：缓存里混了多页）
    seen = []
    blks = [b for b in blks if b.box[3] <= h and b.box[2] <= w]
    t0 = time.time()
    T.render_page(p, blks, fonts, dst=OUT / ("t_" + p.name), opt=OPT,
                  log=lambda m: None)
    dt = time.time() - t0
    total += dt
    print(f"  {p.name}  {w}x{h}  {len(blks)} 块  {dt:.2f}s")
print(f"合计 {total:.1f}s（8 页）")
