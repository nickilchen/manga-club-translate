# -*- coding: utf-8 -*-
"""查清被丢弃的 doc_title / paragraph_title / vertical_text 到底是不是真台词。

这几类标签在成块时被 keep_labels=("text",) 挡掉了。如果它们其实是气泡里的
对白，那就是白白漏字，得把标签加进白名单；如果是整块画面或标题装饰，就是正确丢弃。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import manga18_paddleocr as pd  # noqa: E402

CH = Path(r"C:/Users/wx/Downloads/Manga18/Secret Class/Chapter 317")
WATCH = ("doc_title", "paragraph_title", "vertical_text", "table", "footer")


def main():
    pages = sys.argv[1:] or ["009.jpg", "019.jpg", "021.jpg", "022.jpg", "025.jpg"]
    eng = pd.PaddleEngine(pd.PaddleOptions(
        token="a9c1713fbd18f2f1c066fd6cbe3cbe5e28e87017"), log=lambda m: None)
    for name in pages:
        w, h, regions = eng.read_regions(CH / name)
        print(f"\n=== {name}  {w}x{h}  {len(regions)} 区域 ===")
        for r in regions:
            x0, y0, x1, y1 = r.box
            hit = "  ★要看" if r.label in WATCH else ""
            print(f"  {r.label:<16} ({x0:4d},{y0:4d},{x1:4d},{y1:4d}) "
                  f"{x1 - x0:4d}x{y1 - y0:<4d} {pd.norm_text(r.text)[:60]!r}{hit}")


if __name__ == "__main__":
    main()
