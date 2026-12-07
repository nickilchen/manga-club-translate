"""逐块计时，并数一下每个块到底试了几个底色候选。"""
import sys
import time
from pathlib import Path

sys.path.insert(0, r"D:/workbuddy/club-download")
import manga18_translate as T
from PIL import Image

SRC = Path(r"C:/Users/wx/Downloads/Manga18/Secret Class/Chapter 317/001.jpg")
BOXES = [(290, 1603, 459, 1737), (510, 1673, 678, 1875), (225, 2086, 358, 2194),
         (79, 2509, 196, 2603), (314, 3162, 398, 3227), (189, 3822, 510, 4104)]

with Image.open(SRC) as im:
    whole = im.convert("RGB")
print("整页尺寸", whole.size, "像素", whole.size[0] * whole.size[1])

orig_erase = T._erase_mask
calls = []


def timed_erase(*a, **kw):
    t0 = time.time()
    r = orig_erase(*a, **kw)
    calls.append((time.time() - t0, a[3], kw.get("seal"), r))
    return r


T._erase_mask = timed_erase

OPT = T.RenderOptions()
for box in BOXES:
    calls.clear()
    probe = whole.copy()
    t0 = time.time()
    hit = T._try_erase(probe, box, OPT, lambda m: None)
    dt = time.time() - t0
    n = len(calls)
    kinds = [("√" if c[3] else "×") for c in calls]
    slow = [f"{c[0]:.2f}s" for c in sorted(calls, reverse=True)[:3]]
    print(f"  块 {box}  {dt:5.2f}s  试了 {n} 次底色 [{''.join(kinds)}]  "
          f"最慢三次 {slow}  结果={bool(hit)}")
