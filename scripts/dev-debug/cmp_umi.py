# -*- coding: utf-8 -*-
"""逐页对照 Umi-OCR 引擎与本地 RapidOCR 引擎。

为什么要有这个：两个引擎是同一个引擎族（都是 PaddleOCR 系），但一个跑在
Umi-OCR 进程里、一个跑在 Python 里，**参数不同、预处理不同**（比如边长限制），
结果可能差别很大。这个脚本把每一页的两边输出并排打出来，专门看：

  · 成块数差多少、差在哪几页（整页归零是最要紧的信号）；
  · 字面精度（谁丢空格、谁把 `AH!` 读成 `AHL`）；
  · 每个页面各自的耗时。

Umi-OCR 必须已经在跑（默认 127.0.0.1:1224）。切片要 Pillow，所以用 venv 解释器跑：

    .venv\\Scripts\\python.exe debug/cmp_umi.py "debug/ch317_paddle/Chapter 317"

只跑几页：

    .venv\\Scripts\\python.exe debug/cmp_umi.py <目录> --pages 1,2,3
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import manga18_ocr as ocr          # noqa: E402
import manga18_umi as um           # noqa: E402

IMG = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp")


def pages_of(d: Path, want: str) -> list[Path]:
    out = [p for p in sorted(d.iterdir())
           if p.is_file() and p.suffix.lower() in IMG and not p.name.startswith(".")]
    if want:
        # 页名主干是 `001` / `027` 这种零填充形式，但人写 --pages 时习惯写 1,27。
        # 两种都认：数字按数值比，非数字按字符串比。
        keep = {s.strip() for s in want.split(",") if s.strip()}
        keep_num = {int(s) for s in keep if s.isdigit()}

        def hit(stem: str) -> bool:
            if stem in keep:
                return True
            return stem.isdigit() and int(stem) in keep_num

        out = [p for p in out if hit(p.stem)]
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="Umi-OCR vs 本地 RapidOCR 逐页对照")
    ap.add_argument("chapter", type=Path, help="章节目录（含 001.jpg …）")
    ap.add_argument("--pages", default="", help="只跑这几页，逗号分隔，按文件名主干（如 1,2,3）")
    ap.add_argument("--umi-url", default=um.DEFAULT_URL)
    ap.add_argument("--umi-lang", default="", help="默认空 = 用 Umi 自己的默认模型")
    ap.add_argument("--limit-side", type=int, default=999999,
                    help="Umi 的 ocr.limit_side_len（默认 999999 不缩边；"
                         "试过 960 会丢掉拟声词）")
    ap.add_argument("--slice-h", type=int, default=0,
                    help="切片高度。**默认 0 = 不切**（和引擎出厂默认一致）；"
                         "给正数才切片，那时需要 Pillow")
    ap.add_argument("--no-ocr", action="store_true", help="跳过本地 RapidOCR 那一列")
    args = ap.parse_args()

    pages = pages_of(args.chapter, args.pages)
    if not pages:
        print(f"× {args.chapter} 里没有图片")
        return 2

    u_opt = um.UmiOptions(url=args.umi_url, language=args.umi_lang,
                          limit_side_len=args.limit_side,
                          slice_h=args.slice_h)
    u_eng = um.UmiEngine(u_opt, log=lambda m: None)
    u_eng.check_health()
    print(f"Umi-OCR：{args.umi_url}  language={args.umi_lang or '(默认)'}  "
          f"limit_side_len={args.limit_side}  slice_h={args.slice_h}")

    o_eng = None
    if not args.no_ocr:
        if not ocr.have_engine():
            print("（本地 RapidOCR 没装，跳过对照列）")
        else:
            o_eng = ocr.OcrEngine(ocr.OcrOptions(), log=lambda m: None)

    print(f"\n{'页':>4} | {'umi 行':>6} {'umi 块':>6} {'umi s':>6} | "
          f"{'ocr 块':>6} {'ocr s':>6} | 备注")
    print("-" * 78)

    tu = to = bu = bo = lu = lo = 0
    zero_u, zero_o = [], []
    for p in pages:
        t0 = time.time()
        try:
            w, h, lines = u_eng.read_lines(p)
            blocks = um.lines_to_blocks(lines, u_opt, True)
            u_s = time.time() - t0
            u_n, u_b = len(lines), len(blocks)
        except um.UmiError as e:
            print(f"{p.stem:>4} |   Umi 出错：{str(e).splitlines()[0]}")
            continue
        lu += u_n
        bu += u_b
        tu += u_s
        if not u_b:
            zero_u.append(p.stem)

        o_s = 0.0
        o_b = 0
        if o_eng is not None:
            t1 = time.time()
            _, o_blk, _ = o_eng.read_blocks(p, keep_sfx=True)
            o_s = time.time() - t1
            o_b = len(o_blk)
            bo += o_b
            to += o_s
            if not o_b:
                zero_o.append(p.stem)

        note = "umi 归零!" if not u_b else ""
        o_cell = "      -" if o_eng is None else f"{o_b:>5} {o_s:>6.1f}"
        print(f"{p.stem:>4} | {u_n:>6} {u_b:>6} {u_s:>6.1f} | {o_cell} | {note}")

    print("-" * 78)
    print(f"合计 umi：{lu} 行 / {bu} 块 / {tu:.1f}s（{tu / max(1, len(pages)):.1f}s 每页）")
    if o_eng is not None:
        print(f"合计 ocr：{bo} 块 / {to:.1f}s（{to / max(1, len(pages)):.1f}s 每页）")
    if zero_u:
        print("umi 整页归零的页：", ",".join(zero_u))
    if zero_o:
        print("ocr 整页归零的页：", ",".join(zero_o))
    print(f"\n（Umi 内部调用次数 {u_eng.calls}，切片 {u_eng.slices} 段）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
