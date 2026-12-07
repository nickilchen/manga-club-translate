"""分开量：OCR 多久、嵌字渲染多久、渲染里又慢在哪。"""
import cProfile
import pstats
import sys
import time
from pathlib import Path

sys.path.insert(0, r"D:/workbuddy/club-download")
import manga18_translate as T
from manga18_ocr import OcrEngine, OcrOptions

SRC = Path(r"C:/Users/wx/Downloads/Manga18/Secret Class/Chapter 317/001.jpg")

eng = OcrEngine()
t0 = time.time()
lang, blocks, ns = eng.read_blocks(SRC, keep_sfx=True)
print(f"OCR：{time.time() - t0:.2f}s   切片 {ns}   语种 {lang}   {len(blocks)} 块")
for b in blocks:
    print("   ", b.box, repr(b.text[:44]))

fonts = T.FontBook(T.find_cjk_font())
OPT = T.RenderOptions()
blks = [T.Block(box=b.box, text=b.text, zh="测试译文", kind=b.kind) for b in blocks]

t0 = time.time()
T.render_page(SRC, blks, fonts, dst=Path(r"D:/workbuddy/club-download/debug/ch317/p_001.jpg"),
              opt=OPT, log=lambda m: None)
print(f"\nrender_page：{time.time() - t0:.2f}s（{len(blks)} 块）")

pr = cProfile.Profile()
pr.enable()
T.render_page(SRC, blks, fonts,
              dst=Path(r"D:/workbuddy/club-download/debug/ch317/p_001.jpg"),
              opt=OPT, log=lambda m: None)
pr.disable()
pstats.Stats(pr).sort_stats("tottime").print_stats(12)
