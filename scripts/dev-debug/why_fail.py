"""全章扫描：每个「被放弃」的文字块，到底卡在哪一道判据上。

背景：整章 80 块里有约 13 块抹字失败，退回「整框涂底色」——那会在画面上留下一块
矩形底板，四角压在画面上，一眼能看见。要修就得先知道它们是怎么失败的：
是覆盖率差一点？是 mad 超了？还是候选底色压根选错了？

只看「失败/成功」这个布尔值是改不动参数的，必须把每个候选的中间量摆出来。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, r"D:/workbuddy/club-download")

from PIL import Image  # noqa: E402

import manga18_translate as T  # noqa: E402

ROOT = Path(r"C:/Users/wx/Downloads/Manga18/Secret Class/Chapter 317")


def why_failed(cand, opt):
    """返回这个候选被否掉的原因（空字符串 = 会通过）。"""
    mask, cov, mad, sh, kind, fill = cand
    if mad > opt.max_mad:
        return f"mad {mad:.1f} > {opt.max_mad:g}"
    if cov < opt.min_any_frac:
        return f"覆盖 {cov:.3f} < min_any {opt.min_any_frac:g}"
    if kind == "bubble":
        if sh < opt.min_bg_share:
            return f"bg_share {sh:.3f} < {opt.min_bg_share:g}"
        if cov < opt.min_coverage:
            return f"覆盖 {cov:.3f} < min_cov {opt.min_coverage:g}（差 {(opt.min_coverage - cov) * 100:.1f} 个点）"
    elif not (opt.min_stroke_frac <= cov <= opt.max_stroke_frac):
        return f"覆盖 {cov:.3f} 不在 [{opt.min_stroke_frac:g},{opt.max_stroke_frac:g}] 内"
    return ""


def best_of(region, cbox, opt, win):
    """按 _pick_bg 的候选顺序逐个试，返回 (是否通过, 最好的那个候选, 原因)。"""
    x0, y0, x1, y1 = cbox
    base_area = float((x1 - x0) * (y1 - y0))
    inner = region.crop(cbox)
    cands = T._mode_colors(inner, 3) + T._mode_colors(region, 2)
    cands += [(255, 255, 255), (20, 20, 20)]
    uniq = []
    for c in cands:
        c = (int(c[0]), int(c[1]), int(c[2]))
        if all(max(abs(c[i] - u[i]) for i in range(3)) >= opt.erase_thresh
               for u in uniq):
            uniq.append(c)
    scored = [(c, T._near_share(inner, c, opt.erase_thresh)) for c in uniq]
    kept = [c for c, s in scored if s >= 0.10]
    if not kept:
        kept = [c for c, _s in sorted(scored, key=lambda p: -p[1])[:3]]
    limit = int(base_area * opt.max_solid_ratio)

    best = None
    for bg in kept:
        for seal in (3, 7):
            got = T._erase_mask(region, cbox, cbox, bg, opt.erase_thresh,
                                seal=seal, limit=limit, win=win)
            if not got:
                break
            if not why_failed(got, opt):
                return True, (bg,) + got, ""
            if best is None or got[1] > best[1][1]:
                best = (bg, got, why_failed(got, opt))
    if best is None:
        return False, None, "所有候选都抠不出东西"
    return False, (best[0],) + best[1], best[2]


def main() -> int:
    data = json.loads((ROOT / "译文.json").read_text(encoding="utf-8"))
    opt = T.RenderOptions()
    fails = []
    n_ok = 0
    for pg in data["pages"]:
        name = pg["file"]
        with Image.open(ROOT / name) as im:
            rgb = im.convert("RGB")
        w, h = rgb.size
        for blk in pg.get("blocks") or []:
            box = T._clamp_box(tuple(blk["box"]), w, h)
            if box is None:
                continue
            bw, bh = box[2] - box[0], box[3] - box[1]
            px_, py_ = int(bw * opt.max_grow), int(bh * opt.max_grow)
            win = (max(0, box[0] - px_), max(0, box[1] - py_),
                   min(w, box[2] + px_), min(h, box[3] + py_))
            ok, cand, why = best_of(rgb, box, opt, win)
            if ok:
                n_ok += 1
            else:
                fails.append((name, box, blk["kind"], cand, why))

    print(f"通过 {n_ok}，失败 {len(fails)}")
    print(f"\n{'页':<9}{'类型':<7}{'尺寸':>10}{'候选底色':>16}{'判定':>8}"
          f"{'覆盖':>8}{'mad':>7}  失败原因")
    for name, box, kind, cand, why in fails:
        if cand is None:
            print(f"{name:<9}{kind:<7}{f'{box[2]-box[0]}x{box[3]-box[1]}':>10}"
                  f"{'-':>16}{'-':>8}{'-':>8}{'-':>7}  {why}")
        else:
            bg, mask, cov, mad, sh, gk, fill = cand
            print(f"{name:<9}{kind:<7}{f'{box[2]-box[0]}x{box[3]-box[1]}':>10}"
                  f"{str(bg):>16}{gk:>8}{cov:>8.3f}{mad:>7.1f}  {why}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
