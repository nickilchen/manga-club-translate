"""对照 ppocr（在线 PP-OCRv6）与 ocr（本地 RapidOCR）在同一页上的成块结果。

为什么需要：
  两个引擎给的都是「行级框」，下游都走 group_lines 聚合成气泡块。只看译文条数
  会被「同一条对白被切成两半 / 两块被并成一块」这类差异骗过去 —— 必须逐块打出
  文字和框，肉眼核对「哪些对白两块引擎都认出来了」。

用法：
  PADDLEOCR_TOKEN=xxx python debug/cmp_ppocr.py <章节目录> [页码 ...]
  PADDLEOCR_TOKEN=xxx .venv/Scripts/python.exe debug/cmp_ppocr.py <章节目录> 1 2
（跑 ocr 那侧需要装了 rapidocr 的解释器，所以用 venv 的解释器跑整个脚本。）
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(r"D:/workbuddy/club-download")
sys.path.insert(0, str(ROOT))

import manga18_ocr as ocr_mod          # noqa: E402
import manga18_ppocr as pp_mod          # noqa: E402


def show(tag: str, blocks) -> None:
    print(f"  -- {tag}: {len(blocks)} 块 --")
    for b in blocks:
        x0, y0, x1, y1 = b.box
        txt = (b.text or "").replace("\n", " / ")
        kind = getattr(b, "kind", "")
        print(f"     [{x0:4d},{y0:5d},{x1:4d},{y1:5d}] ({kind:9s}) {txt!r}")


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    chap = Path(sys.argv[1])
    pages = sys.argv[2:] or ["1", "2", "3"]
    token = os.environ.get("PADDLEOCR_TOKEN", "")

    pp = pp_mod.PpOcrEngine(pp_mod.PpOcrOptions(token=token), log=lambda s: None)
    oc = None
    try:
        oc = ocr_mod.OcrEngine(ocr_mod.OcrOptions(), log=lambda s: None)
    except Exception as e:  # noqa: BLE001
        print("本地 RapidOCR 不可用：", e)

    for pg in pages:
        imgs = sorted(chap.glob(f"{int(pg):03d}.*"))
        if not imgs:
            print(f"第 {pg} 页找不到图片")
            continue
        p = imgs[0]
        print(f"\n===== 第 {pg} 页 {p.name} =====")
        try:
            _lang, a, _n = pp.read_blocks(p)
            show("PP-OCRv6", a)
        except Exception as e:  # noqa: BLE001
            print("  PP-OCRv6 失败：", e)
        if oc is not None:
            try:
                _lang, b, _n = oc.read_blocks(p)
                show("RapidOCR", b)
            except Exception as e:  # noqa: BLE001
                print("  RapidOCR 失败：", e)

    if pp.jobs:
        print(f"\nPP-OCRv6：提交 {pp.jobs} 个任务，网络等待合计 {pp.seconds:.0f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
