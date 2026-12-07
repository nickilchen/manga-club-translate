"""两套识别引擎在同一章上的逐页对比：谁在哪页多认/少认了什么。

为什么按页比：总块数（80 vs 48）只能说明「有差距」，说明不了差距是
「某个引擎在某类页面上系统性失灵」还是「两边随机漏一点」。
拆到页级才能看出规律 —— 比如 paddle 是不是只在「画面占满格」的页上归零。

用法：
  python cmp_engines.py                # 打表
  python cmp_engines.py 003 008 025    # 顺便把这几页的块列表打出来
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

OCR = Path(r"C:/Users/wx/Downloads/Manga18/Secret Class/Chapter 317/译文.json")
PD = Path(r"D:/workbuddy/club-download/debug/ch317_paddle/Chapter 317/译文.json")


def load(p: Path) -> dict:
    d = json.loads(p.read_text(encoding="utf-8"))
    return {pg["file"]: pg for pg in d["pages"]}


def nblk(pg: dict) -> int:
    return len(pg.get("blocks") or [])


def main() -> int:
    a, b = load(OCR), load(PD)
    names = sorted(set(a) | set(b))
    print(f"{'页':<9}{'ocr':>5}{'paddle':>8}{'差':>6}   说明")
    ta = tb = 0
    rows = []
    for n in names:
        pa, pb = a.get(n, {}), b.get(n, {})
        na, nb = nblk(pa), nblk(pb)
        ta += na
        tb += nb
        note = ""
        if na and not nb:
            note = "paddle 全页归零  <== 疑漏"
        elif nb and not na:
            note = "ocr 全页归零"
        elif abs(na - nb) >= 3:
            note = "差 >=3"
        rows.append((n, na, nb, note))
    for n, na, nb, note in rows:
        print(f"{n:<9}{na:>5}{nb:>8}{na - nb:>6}   {note}")
    print(f"\n合计  ocr={ta}  paddle={tb}")

    if len(sys.argv) > 1:
        for want in sys.argv[1:]:
            for n in names:
                if not n.startswith(want):
                    continue
                print(f"\n===== {n} =====")
                pa, pb = a.get(n, {}), b.get(n, {})
                la = [blk.get("text", "") for blk in (pa.get("blocks") or [])]
                lb = [blk.get("text", "") for blk in (pb.get("blocks") or [])]
                print(f"  ocr   lang={pa.get('lang')} err={pa.get('error')}")
                for t in la:
                    print(f"     · {t[:70]}")
                print(f"  paddle lang={pb.get('lang')} err={pb.get('error')}")
                for t in lb:
                    print(f"     · {t[:70]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
