"""统计全章每个文字块最终采纳的底色判定结果，用来给 max_mad 定阈值。

背景：第 008 页那个粉色爆炸气泡内部有大片画面纹理（速度线、渐变），
按「气泡」处理会把它整块涂平。判定它的 mad=25.1，而阈值是 26.0 ——
差 0.9 就漏过去了。所以要把全章的 mad 分布拉出来看：
正常白气泡到底是多少，收紧到哪个值既能挡住 008 又不误伤正常页。
"""
from __future__ import annotations

import json
import statistics
import sys
from pathlib import Path

sys.path.insert(0, r"D:/workbuddy/club-download")

from PIL import Image  # noqa: E402

import manga18_translate as T  # noqa: E402

ROOT = Path(r"C:/Users/wx/Downloads/Manga18/Secret Class/Chapter 317")


def main() -> int:
    data = json.loads((ROOT / "译文.json").read_text(encoding="utf-8"))
    rows = []
    for pg in data["pages"]:
        name = pg["file"]
        with Image.open(ROOT / name) as im:
            rgb = im.convert("RGB")
        w, h = rgb.size
        opt = T.RenderOptions()
        for blk in pg.get("blocks") or []:
            box = tuple(blk["box"])
            bw, bh = box[2] - box[0], box[3] - box[1]
            px, py = int(bw * opt.max_grow), int(bh * opt.max_grow)
            win = (max(0, box[0] - px), max(0, box[1] - py),
                   min(w, box[2] + px), min(h, box[3] + py))
            hit = T._pick_bg(rgb, box, opt, win)
            if hit is None:
                rows.append((name, box, blk["kind"], None))
                continue
            # _pick_bg 返回 (mask, fill, mad, kind, coverage)，注意顺序与 _erase_mask 不同
            mask, fill, mad, kind, coverage = hit
            mbox = mask.getbbox() if hasattr(mask, "getbbox") else None
            mw = (mbox[2] - mbox[0], mbox[3] - mbox[1]) if mbox else (0, 0)
            rows.append((name, box, blk["kind"],
                         (kind, mad, coverage, -1.0, fill, mw, (bw, bh))))

    print(f"{'页':<9}{'类型':<7}{'判定':<8}{'mad':>7}{'覆盖':>7}{'bg占':>7}"
          f"{'掩膜框':>13}{'文字框':>11}{'填充':>16}")
    for name, box, kind, r in rows:
        if r is None:
            print(f"{name:<9}{kind:<7}{'放弃':<8}")
            continue
        gk, mad, cov, sh, fill, mw, bw = r
        print(f"{name:<9}{kind:<7}{gk:<8}{mad:>7.1f}{cov:>7.3f}{sh:>7.3f}"
              f"{str(mw):>13}{str(bw):>11}{str(fill):>16}")

    mads = [r[1][1] for r in rows if r[1] and r[1][0] == "bubble"]
    if mads:
        mads.sort()
        print(f"\n气泡类 mad：n={len(mads)} 最小={mads[0]:.1f} "
              f"中位={statistics.median(mads):.1f} 最大={mads[-1]:.1f}")
        print("全部：", " ".join(f"{m:.1f}" for m in mads))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
