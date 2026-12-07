"""诊断：把 _pick_bg 试过的每个底色候选的判定结果全打出来。

页面 008 上那个粉色爆炸气泡被整块抹掉了 —— 要判断是「底色选错」还是
「窗口/面积上限没兜住」，光看最终图看不出来，得把每一步的中间量摆出来。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, r"D:/workbuddy/club-download")

from PIL import Image  # noqa: E402

import manga18_translate as T  # noqa: E402

ROOT = Path(r"C:/Users/wx/Downloads/Manga18/Secret Class/Chapter 317")

CASES = [
    ("008.jpg", (250, 2721, 579, 2808)),
    ("027.jpg", (145, 3836, 638, 4056)),
]

orig_pick = T._pick_bg


def traced(region, box, opt, win=None):
    cbox = T._clamp_box(box, *region.size)
    x0, y0, x1, y1 = cbox
    base_area = float((x1 - x0) * (y1 - y0))
    inner = region.crop(cbox)
    print(f"    框 {cbox}  {x1-x0}x{y1-y0}  面积 {base_area:.0f}")
    print(f"    硬窗口 win={win}")
    if win:
        print(f"    窗口尺寸 {win[2]-win[0]}x{win[3]-win[1]} "
              f"= {(win[2]-win[0])*(win[3]-win[1]):.0f} px"
              f"  （文字框的 {(win[2]-win[0])*(win[3]-win[1])/base_area:.1f} 倍）")
    cands = []
    cands += T._mode_colors(inner, 3)
    cands += T._mode_colors(region, 2)
    cands += [(255, 255, 255), (20, 20, 20)]
    uniq = []
    for c in cands:
        c = (int(c[0]), int(c[1]), int(c[2]))
        if all(max(abs(c[i] - u[i]) for i in range(3)) >= opt.erase_thresh for u in uniq):
            uniq.append(c)
    scored = [(c, T._near_share(inner, c, opt.erase_thresh)) for c in uniq]
    print("    候选底色（占比）：")
    for c, s in scored:
        print(f"      {c}  框内占比 {s*100:5.1f}%")

    limit = int(base_area * opt.max_solid_ratio)
    print(f"    limit={limit}")
    for bg in uniq:
        for seal in (3, 7):
            got = T._erase_mask(region, cbox, cbox, bg, opt.erase_thresh,
                                seal=seal, limit=limit, win=win)
            if not got:
                print(f"    bg={bg} seal={seal}: _erase_mask 返回 None")
                break
            mask, coverage, mad, bg_share, kind, fill = got
            n = sum(1 for v in mask.tobytes() if v) if hasattr(mask, "tobytes") else -1
            print(f"    bg={bg} seal={seal}: kind={kind} 覆盖率={coverage:.3f} "
                  f"mad={mad:.1f} bg_share={bg_share:.3f} 填充={fill} 掩膜bbox={mask.getbbox() if hasattr(mask,'getbbox') else mask}")
            ok = (mad <= opt.max_mad and coverage >= opt.min_any_frac
                  and (bg_share >= opt.min_bg_share and coverage >= opt.min_coverage
                       if kind == "bubble"
                       else opt.min_stroke_frac <= coverage <= opt.max_stroke_frac))
            print(f"        -> {'采纳' if ok else '否决'}")
            if ok:
                return got
    return None


T._pick_bg = traced

for name, box in CASES:
    print(f"\n===== {name} 块 {box} =====")
    with Image.open(ROOT / name) as im:
        rgb = im.convert("RGB")
    opt = T.RenderOptions()
    bw, bh = box[2] - box[0], box[3] - box[1]
    px, py = int(bw * opt.max_grow), int(bh * opt.max_grow)
    w, h = rgb.size
    win = (max(0, box[0] - px), max(0, box[1] - py),
           min(w, box[2] + px), min(h, box[3] + py))
    traced(rgb, box, opt, win)
