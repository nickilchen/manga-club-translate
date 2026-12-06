#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OCR 识别率探针 —— 只回答一个问题：本地 OCR 能不能读懂这些漫画页上的字。

它不翻译、不嵌字、不碰现有代码，只把 OCR 的结果摊开给你看：
  · 检出多少个文字框、平均置信度多少
  · 认出来的原文长什么样（最关键：通顺说明能用，乱码说明不能用）
  · 顺带出一张标框图，肉眼确认框位置准不准

长条漫必须切片再送，否则检测模型会把 14000px 的长边压到 700 多，
文字只剩几个像素，等于白跑。切片高度和重叠可以调。

用法：
    python tests/ocr_probe.py "C:/Users/wx/Downloads/Manga18/Secret Class/Chapter 317"
    python tests/ocr_probe.py <目录> --limit 3 --slice-h 1200 --overlap 150
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import List, Optional, Tuple

IMG_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}

HANGUL = lambda c: "\uac00" <= c <= "\ud7a3" or "\u1100" <= c <= "\u11ff"
LATIN = lambda c: ("a" <= c.lower() <= "z")
CJK = lambda c: "\u4e00" <= c <= "\u9fff"


def find_images(target: Path) -> List[Path]:
    if target.is_file():
        return [target] if target.suffix.lower() in IMG_EXT else []
    out = [p for p in sorted(target.rglob("*")) if p.suffix.lower() in IMG_EXT]
    return sorted(out, key=lambda p: (str(p.parent), p.name))


# --------------------------------------------------------------------------- 切片

def plan_slices(h: int, slice_h: int, overlap: int) -> List[Tuple[int, int]]:
    """把高 h 的长条切成 [(y0, y1), ...]，末段不足则并入前一段。"""
    if h <= slice_h:
        return [(0, h)]
    step = max(1, slice_h - overlap)
    segs = []
    y = 0
    while y < h:
        y1 = min(h, y + slice_h)
        segs.append((y, y1))
        if y1 >= h:
            break
        y += step
    # 末段太窄就并进上一段
    if len(segs) >= 2 and segs[-1][1] - segs[-1][0] < slice_h * 0.35:
        prev = segs[-2]
        segs[-2] = (prev[0], segs[-1][1])
        segs.pop()
    return segs


# --------------------------------------------------------------------------- 引擎

def build_engine(lang: str = "ch", det_limit: int = 1600, verbose: bool = True,
                 min_height: int = 30, wh_ratio: float = 8.0,
                 text_score: float = 0.5):
    """构造 RapidOCR。

    rapidocr-onnxruntime 的 __init__ 只收 **kwargs，签名探测不到参数名，
    所以这里直接按 1.2.3 的约定传，失败再退回默认。

    关键字路由（见 utils.py parse_kwargs）：
      det_* -> 检测；rec_* -> 识别；cls_* -> 方向；其余 -> Global
      Global.min_height      小于这个高度的框直接丢（默认 30）
      Global.width_height_ratio  宽高比超过这个值的框直接丢（默认 8）
    这两个默认值对漫画偏严，可能把长条台词和小字吃掉，所以开放出来对比。

    包内自带的是 PP-OCRv3 中英模型，英文内容直接够用；韩文要另外放模型文件。
    """
    from rapidocr_onnxruntime import RapidOCR

    kw = {}
    # limit_type=max 且给足上限，切片就不会被二次缩小，小字号才保得住。
    # 注意：1.2.3 的 update_det_params 会直接读 det_dict['model_path']，
    # 所以传任何 det_* 都必须同时带上 det_model_path，否则 KeyError。
    if det_limit:
        kw["det_limit_side_len"] = det_limit
        kw["det_limit_type"] = "max"
        kw["det_model_path"] = None
    if min_height is not None:
        kw["min_height"] = min_height
    if wh_ratio is not None:
        kw["width_height_ratio"] = wh_ratio
    if text_score is not None:
        kw["text_score"] = text_score

    if lang not in ("ch", "default"):
        model = _find_rec_model(lang)
        if model:
            kw["rec_model_path"] = str(model)
            if verbose:
                print(f"  使用 {lang} 识别模型：{model.name}")
        elif verbose:
            print(f"  [!] 找不到 {lang} 识别模型，退回默认中英模型")

    try:
        return RapidOCR(**kw)
    except Exception as e:  # noqa: BLE001
        if verbose:
            print(f"  [!] 带参构造失败（{type(e).__name__}），退回默认配置")
        return RapidOCR()


def _find_rec_model(lang: str) -> Optional[Path]:
    """在包里翻 korean / en 的识别模型文件。"""
    try:
        import rapidocr_onnxruntime as pkg
        root = Path(pkg.__file__).parent
    except Exception:
        return None
    pats = {
        "korean": ["*korean*rec*.onnx", "*korean*.onnx"],
        "en": ["*en_*rec*.onnx", "*en*rec*.onnx"],
    }.get(lang, [f"*{lang}*.onnx"])
    for pat in pats:
        hits = sorted(root.rglob(pat))
        if hits:
            return hits[0]
    return None


def run_engine(engine, im):
    """跑一次 OCR，返回 [(四点坐标, 文本, 置信度), ...]。"""
    import numpy as np

    arr = np.array(im.convert("RGB"))
    out = engine(arr)
    # 不同版本返回 (result, elapse) 或直接 result
    res = out[0] if isinstance(out, tuple) else out
    if not res:
        return []
    items = []
    for row in res:
        try:
            box, text, score = row[0], row[1], float(row[2])
        except (IndexError, TypeError, ValueError):
            continue
        pts = [(float(p[0]), float(p[1])) for p in box]
        items.append((pts, str(text), score))
    return items


# --------------------------------------------------------------------------- 统计

def _overlap(a, b) -> float:
    """交叠面积 / 较小框面积。

    这里**故意不用 IoU**：同一处被检出两次时，两个框常常一大一小地嵌套，
    IoU 会被小框拉低到看不出重复（小框占大框 25% 时 IoU 只有 0.2）。
    用「较小框被覆盖的比例」才抓得住。
    """
    ix0, iy0 = max(a[0], b[0]), max(a[1], b[1])
    ix1, iy1 = min(a[2], b[2]), min(a[3], b[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter = (ix1 - ix0) * (iy1 - iy0)
    area_a = (a[2] - a[0]) * (a[3] - a[1])
    area_b = (b[2] - b[0]) * (b[3] - b[1])
    small = min(area_a, area_b)
    return inter / small if small > 0 else 0.0


def dedup_items(items, overlap_thresh: float = 0.60):
    """去掉同一处被重复检出的框。

    检测器会让同一块文字出两个框，而且**两次的文字往往不一样**
    （实测 0.57 'AOUMMA' vs 0.70 'AJUMMA'），所以只按文本去重会漏。
    做法：按置信度从高到低扫，与已保留的框交叠过多就丢弃 ——
    留下的是认得更好的那一个。
    """
    kept = []
    for b, t, s in sorted(items, key=lambda x: -x[2]):
        if any(_overlap(b, kb) > overlap_thresh for kb, _t, _s in kept):
            continue
        kept.append((b, t, s))
    kept.sort(key=lambda x: (x[0][1], x[0][0]))     # 排回阅读顺序
    return kept


def compose(text: str) -> Counter:
    c = Counter()
    for ch in text:
        if HANGUL(ch):
            c["hangul"] += 1
        elif LATIN(ch):
            c["latin"] += 1
        elif CJK(ch):
            c["cjk"] += 1
        elif ch.isdigit():
            c["digit"] += 1
        elif not ch.isspace():
            c["punct"] += 1
    return c


def draw_boxes(im, items, path: Path):
    """把检出的框画回图上，缩到可看的尺寸存一份，肉眼核对用。"""
    from PIL import ImageDraw

    vis = im.convert("RGB").copy()
    d = ImageDraw.Draw(vis)
    for pts, _t, _s in items:
        d.line(list(pts) + [pts[0]], fill=(226, 75, 74), width=3)
    w, h = vis.size
    if h > 4000:
        k = 4000 / h
        vis = vis.resize((max(1, int(w * k)), 4000), 1)
    vis.save(path)


# --------------------------------------------------------------------------- 自检

def _selftest() -> int:
    """离线自检：只测探针自己的逻辑，不加载 OCR 模型、不联网。

    挑的都是「算错了会静默给出错误结论」的地方：切片漏段会让后期漏字、
    去重过头会把并排的两行台词合并成一句、语种判错会选错识别模型。
    """
    checks: List[Tuple[str, bool, str]] = []

    def ok(name: str, cond, detail: str = "") -> None:
        checks.append((name, bool(cond), detail))

    # ---- 切片：漏一段就是漏一片字 ----
    segs = plan_slices(1661, 1600, 200)
    ok("切片：短图只切一段", len(segs) == 1, f"{segs}")
    ok("切片：单段完整覆盖", segs == [(0, 1661)], f"{segs}")

    h = 14531
    segs = plan_slices(h, 1200, 150)
    ok("切片：长图切成多段", len(segs) > 5, f"{len(segs)} 段")
    ok("切片：每段不超过上限", all(b - a <= 1200 for a, b in segs))
    ok("切片：首段从 0 开始", segs[0][0] == 0, f"{segs[0]}")
    ok("切片：末段到图底结束", segs[-1][1] == h, f"{segs[-1]}")
    gap_free = all(b0 <= a1 for (a0, a1), (b0, b1) in zip(segs, segs[1:]))
    ok("切片：相邻段之间没有空洞（关键：漏一段就漏字）", gap_free, f"{segs[:3]}…")
    segs2 = plan_slices(2400, 1200, 150)
    ok("切片：末段过窄时并入前一段",
       len(segs2) > 1 and all(b - a >= 1200 * 0.35 for a, b in segs2[1:]),
       f"{segs2}")
    ok("切片：图高为 0 也不炸", isinstance(plan_slices(0, 1200, 150), list))

    # ---- 语种判定：判错就会选错识别模型 ----
    ok("语种：韩文", compose("안녕하세요")["hangul"] == 5)
    ok("语种：拉丁字母", compose("Hello")["latin"] == 5)
    ok("语种：中文", compose("你好")["cjk"] == 2)
    c = compose("12!?")
    ok("语种：数字与标点分开统计", c["digit"] == 2 and c["punct"] == 2, f"{dict(c)}")

    # ---- 交叠度量：用 IoU 会在这两个场景失手，所以特意测 ----
    A = (10, 10, 110, 60)
    ok("交叠：同一个框为 1.0", abs(_overlap(A, A) - 1.0) < 1e-9)
    ok("交叠：小框嵌在大框内仍算 1.0（IoU 在这里只剩 0.2）",
       abs(_overlap((20, 20, 60, 45), A) - 1.0) < 1e-9)
    ok("交叠：左右不相交为 0", _overlap(A, (200, 10, 300, 60)) == 0.0)
    ok("交叠：上下不相交为 0", _overlap(A, (10, 200, 110, 250)) == 0.0)

    # ---- 去重：最要紧的是别把并排/紧贴的台词合并掉 ----
    L1 = ((189, 3822, 510, 3867), "NOW THAT", 0.83)
    L2 = ((219, 3870, 485, 3913), "WE'RE ALL", 0.82)
    L3 = ((169, 3910, 510, 3963), "WARMED UP", 0.79)
    bad = ((380, 3267, 574, 3299), "AOUMMA", 0.57)
    good = ((378, 3269, 575, 3306), "AJUMMA", 0.70)

    r = dedup_items([bad, good])
    ok("去重：同一处检出两次只留一个", len(r) == 1, f"{r}")
    ok("去重：留下置信度高的那个", len(r) == 1 and r[0][1] == "AJUMMA", f"{r}")

    r = dedup_items([L1, L2, L3])
    ok("去重：气泡内紧贴的相邻行不被合并（关键回归项）", len(r) == 3, f"{len(r)} 条")

    r = dedup_items([((10, 10, 110, 60), "LEFT", 0.9),
                     ((200, 10, 300, 60), "RIGHT", 0.9)])
    ok("去重：左右并排的框都保留", len(r) == 2, f"{r}")

    r = dedup_items([bad, good, L1, L2, L3])
    ok("去重：混合输入结果正确", len(r) == 4, f"{len(r)} 条")
    ys = [x[0][1] for x in r]
    ok("去重：输出按阅读顺序排回", ys == sorted(ys), f"{ys}")
    ok("去重：空输入返回空", dedup_items([]) == [])

    # ---- 找图 ----
    here = Path(__file__).parent
    imgs = find_images(here)
    ok("找图：目录里能找出图片", len(imgs) >= 1, f"{len(imgs)} 张")
    ok("找图：只挑图片扩展名", all(p.suffix.lower() in IMG_EXT for p in imgs))
    ok("找图：传非图片文件返回空", find_images(Path(__file__)) == [])

    # ---- 标框图（要 Pillow，没装就跳过而不是判失败）----
    try:
        from PIL import Image
    except ImportError:
        ok("标框图：无 Pillow 跳过（不算失败）", True)
    else:
        tmp = Path(tempfile.mkdtemp(prefix="ocrprobe_"))
        try:
            im = Image.new("RGB", (200, 120), "white")
            draw_boxes(im, [([(10, 10), (100, 10), (100, 40), (10, 40)],
                             "x", 0.9)], tmp / "t.png")
            ok("标框图：能出文件", (tmp / "t.png").exists())
            with Image.open(tmp / "t.png") as o:
                ok("标框图：尺寸不被改动", o.size == (200, 120), f"{o.size}")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    # ---- 引擎未装时要给得出人话，而不是崩 ----
    try:
        import rapidocr_onnxruntime  # noqa: F401
        ok("引擎：rapidocr 已安装", True)
    except ImportError:
        ok("引擎：未安装（跑真实识别前需 pip install rapidocr-onnxruntime）", True)

    # ---- 输出 ----
    passed = sum(1 for _n, c, _d in checks if c)
    total = len(checks)
    print("=" * 62)
    print("  OCR 探针自检（离线，不加载模型）")
    print("=" * 62)
    for name, cond, detail in checks:
        mark = "√" if cond else "×"
        line = f"  {mark} {name}"
        if not cond and detail:
            line += f"    <- 实际：{detail}"
        print(line)
    print("-" * 62)
    print(f"{passed}/{total} 项通过")
    if passed != total:
        print(f"失败 {total - passed} 项：")
        for name, cond, detail in checks:
            if not cond:
                print(f"  - {name}  {detail}")
    return 0 if passed == total else 1


# --------------------------------------------------------------------------- 主流程

def probe_page(engine, path: Path, slice_h: int, overlap: int,
               draw: bool, outdir: Path) -> dict:
    from PIL import Image

    t0 = time.time()
    with Image.open(path) as im:
        im.load()
        w, h = im.size
        segs = plan_slices(h, slice_h, overlap)
        all_items: List[Tuple[Tuple[int, int, int, int], str, float]] = []
        for (y0, y1) in segs:
            crop = im.crop((0, y0, w, y1))
            for pts, text, score in run_engine(engine, crop):
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                bx = (int(min(xs)), int(min(ys)) + y0,
                      int(max(xs)), int(max(ys)) + y0)
                all_items.append((bx, text, score))
            crop.close()

        if draw:
            vis_items = [([(b[0], b[1]), (b[2], b[1]), (b[2], b[3]), (b[0], b[3])],
                          t, s) for b, t, s in all_items]
            draw_boxes(im, vis_items, outdir / (path.stem + "_boxes.png"))

    scores = [s for _b, _t, s in all_items]
    joined = " ".join(t for _b, t, _s in all_items)
    comp = compose(joined)

    # 同一处被检出多次的，按交叠去重（留下置信度高的那个）
    uniq = dedup_items(all_items)

    return {
        "file": str(path),
        "size": [w, h],
        "slices": len(segs),
        "boxes": len(all_items),
        "boxes_dedup": len(uniq),
        "per_kpx": round(len(all_items) / max(1, h / 1000.0), 2),
        "mean_score": round(sum(scores) / len(scores), 3) if scores else 0.0,
        "chars": dict(comp),
        "secs": round(time.time() - t0, 2),
        "items": [{"box": list(b), "text": t, "score": round(s, 3)}
                  for b, t, s in uniq],
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="OCR 识别率探针")
    ap.add_argument("target", nargs="?", help="目录或图片")
    ap.add_argument("--selftest", action="store_true",
                    help="只跑离线自检，不加载 OCR 模型、不联网")
    ap.add_argument("--limit", type=int, default=3, help="最多测几张（默认 3）")
    ap.add_argument("--slice-h", type=int, default=1200, help="切片高度（默认 1200）")
    ap.add_argument("--overlap", type=int, default=150, help="切片重叠（默认 150）")
    ap.add_argument("--det-limit", type=int, default=1600, help="检测模型长边上限")
    ap.add_argument("--lang", default="ch", help="识别模型：ch(中英) / korean / en")
    ap.add_argument("--min-height", type=int, default=30,
                    help="丢弃低于此高度的框（默认 30，漫画可试 12）")
    ap.add_argument("--wh-ratio", type=float, default=8.0,
                    help="丢弃宽高比大于此值的框（默认 8，漫画可试 25）")
    ap.add_argument("--text-score", type=float, default=0.5,
                    help="识别置信度低于此值丢弃（默认 0.5）")
    ap.add_argument("--out", default="", help="报告输出目录")
    ap.add_argument("--no-draw", action="store_true", help="不生成标框图")
    args = ap.parse_args(argv)

    if args.selftest:
        return _selftest()
    if not args.target:
        ap.error("要么给 target，要么加 --selftest")

    target = Path(args.target)
    if not target.exists():
        print(f"路径不存在：{target}")
        return 2
    images = find_images(target)
    if not images:
        print(f"没找到图片：{target}")
        return 2

    outdir = Path(args.out) if args.out else (Path(__file__).parent / "ocr_probe_out")
    outdir.mkdir(parents=True, exist_ok=True)

    print("=" * 62)
    print("  OCR 识别率探针")
    print("=" * 62)
    print(f"目标：{target}")
    print(f"图片：{len(images)} 张，本次测前 {min(args.limit, len(images))} 张")
    print(f"切片：高 {args.slice_h}px / 重叠 {args.overlap}px")
    print(f"过滤：最小高 {args.min_height}px / 宽高比 ≤{args.wh_ratio} / "
          f"置信度 ≥{args.text_score}")

    t0 = time.time()
    try:
        engine = build_engine(args.lang, args.det_limit,
                              min_height=args.min_height,
                              wh_ratio=args.wh_ratio,
                              text_score=args.text_score)
    except Exception as e:  # noqa: BLE001
        print(f"\n[x] 引擎初始化失败：{type(e).__name__}: {e}")
        print("    先确认装了：.venv/Scripts/python.exe -m pip install rapidocr-onnxruntime")
        return 3
    print(f"引擎就绪（{time.time() - t0:.1f}s）\n")

    reports = []
    for i, p in enumerate(images[: args.limit], 1):
        print(f"—— ({i}/{min(args.limit, len(images))}) {p.parent.name}/{p.name} ——")
        try:
            rep = probe_page(engine, p, args.slice_h, args.overlap,
                             not args.no_draw, outdir)
        except Exception as e:  # noqa: BLE001
            print(f"   失败：{type(e).__name__}: {e}\n")
            continue
        reports.append(rep)
        print(f"   尺寸 {rep['size'][0]}x{rep['size'][1]}  切 {rep['slices']} 段  "
              f"耗时 {rep['secs']}s")
        print(f"   检出 {rep['boxes']} 框（去重 {rep['boxes_dedup']}）  "
              f"每千像素 {rep['per_kpx']} 框  平均置信度 {rep['mean_score']}")
        print(f"   字符构成 {rep['chars']}")
        shown = sorted(rep["items"], key=lambda x: x["box"][1])[:20]
        print(f"   识别结果（按阅读顺序，最多列 20 条 / 共 {len(rep['items'])}）：")
        for it in shown:
            b = it["box"]
            print(f"     x{b[0]:4d} y{b[1]:5d} {b[2]-b[0]:4d}x{b[3]-b[1]:<3d} "
                  f"[{it['score']:.2f}] {it['text'][:64]}")
        if len(rep["items"]) > len(shown):
            print(f"     …… 其余 {len(rep['items']) - len(shown)} 条见 JSON")
        print()

    if not reports:
        print("没有成功的结果。")
        return 4

    tot_boxes = sum(r["boxes"] for r in reports)
    tot_chars = Counter()
    for r in reports:
        tot_chars.update(r["chars"])
    mean = sum(r["mean_score"] * r["boxes"] for r in reports) / max(1, tot_boxes)

    print("=" * 62)
    print("  汇总")
    print("=" * 62)
    print(f"  测了 {len(reports)} 张，共检出 {tot_boxes} 个文字框")
    print(f"  加权平均置信度 {mean:.3f}")
    print(f"  字符构成 {dict(tot_chars)}")
    hangul = tot_chars.get("hangul", 0)
    latin = tot_chars.get("latin", 0)
    if hangul + latin:
        print(f"  语种倾向 {'韩文' if hangul > latin else '拉丁字母'} "
              f"（韩 {hangul} : 拉 {latin}）")
    print(f"  标框图已存到：{outdir}")

    rep_path = outdir / "report.json"
    rep_path.write_text(json.dumps(reports, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    print(f"  明细 JSON：{rep_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
