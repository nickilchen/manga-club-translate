"""给抹字链路分段计时，找出到底慢在哪一步。"""
import cProfile
import pstats
import sys
import time
from pathlib import Path

sys.path.insert(0, r"D:/workbuddy/club-download")
import manga18_translate as T
from PIL import Image

SRC = Path(r"C:/Users/wx/Downloads/Manga18/Secret Class/Chapter 317/003.jpg")
BOX = (249, 436, 541, 508)
OPT = T.RenderOptions()

with Image.open(SRC) as im:
    im = im.convert("RGB")

t0 = time.time()
hit = T._try_erase(im.copy(), BOX, OPT, lambda m: None)
print(f"_try_erase 一次：{time.time() - t0:.2f}s   结果={hit}")
print()

pr = cProfile.Profile()
pr.enable()
T._try_erase(im.copy(), BOX, OPT, lambda m: None)
pr.disable()
st = pstats.Stats(pr)
st.sort_stats("cumulative")
st.print_stats(14)
