"""宽度破案器：界面被撑宽时，找出是**哪一个控件**把它撑宽的。

体检脚本（check_gui_layout.py）只会说「某某框需求宽 920px，被裁 32px」，
但撑宽它的往往是里面不起眼的某一行、甚至某一个标签。这个脚本从根往下**沿着最宽的
那条链走到叶子**，把链路打出来 —— 一次就能定位，不用一层层手写 print。

为什么必须这么做：tkinter 的 `pack` / `grid` **不会自动换行**，超宽的内容既不加
滚动条也不报错，只是静静地被裁掉。踩过：五个识别引擎平铺一行，第 5 个「Umi-OCR」
整个落到窗口外，用户的结论是「识别引擎里没加上 umi」；还有「翻译」框的提示标签
按自身宽度折行、和 `fill="x"` 成环，量出 896px，把最小宽 900 的窗口顶破。

用法（要带 tkinter 的解释器，不能用托管的 3.13）：
    python debug/drill_layout.py                 # 默认 ocr 引擎
    python debug/drill_layout.py umi 900         # 指定引擎 + 窗口宽 900
"""
from __future__ import annotations

import sys
import tkinter as tk
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def label_of(w) -> str:
    try:
        t = " ".join(str(w.cget("text")).split())
        if t:
            return (t[:38] + "…") if len(t) > 38 else t
    except tk.TclError:
        pass
    return ""


def widest_path(w, depth=0, limit=14, slack=40) -> list:
    """从 w 出发，每一步走向请求宽最大的孩子，返回这条链。

    停在「没有孩子」或「最宽的孩子明显比父容器窄」处 —— 后者说明撑宽这个容器的是
    它**自己**的内边距/边框/另一条并列的兄弟链，不是里面某个叶子控件，再往下走
    只会跟丢。`slack` 是容忍度：父容器的需求宽天然等于「最宽孩子 + 左右内边距 +
    边框」，所以判据**不能**写成「孩子比父容器窄就停」（那样第一步就自己停了 ——
    顶层需求 771、最宽孩子 759，正好差 12 的内边距，实测踩过）。
    """
    chain = [(w, depth)]
    cur = w
    while len(chain) < limit:
        kids = [c for c in cur.winfo_children()
                if c.winfo_manager() in ("pack", "grid", "place")]
        if not kids:
            break
        nxt = max(kids, key=lambda c: c.winfo_reqwidth())
        if nxt.winfo_reqwidth() < cur.winfo_reqwidth() - slack:
            break
        chain.append((nxt, len(chain)))
        cur = nxt
    return chain


def main() -> int:
    engine = sys.argv[1] if len(sys.argv) > 1 else "ocr"
    win_w = int(sys.argv[2]) if len(sys.argv) > 2 else 1020

    import manga18_gui as G

    # 和 main() 走同一条路：先设 DPI 感知再建窗口。不设的话量到的是**另一套**尺寸
    # （本程序是 DPI 感知的，125% 缩放下同一份代码的需求宽也能差出几十像素）。
    sc = G.enable_dpi_awareness()
    root = tk.Tk()
    app = G.App(root)
    app.var_tr_engine.set(engine)
    app._on_engine()
    root.deiconify()
    root.geometry(f"{win_w}x700")
    root.update()

    print(f"（引擎 {engine}，窗口宽 {win_w}，DPI 缩放 {sc:g}）")
    print(f"整窗需求宽 {root.winfo_reqwidth()}px\n")
    print("最宽的控件链（每一层都取请求宽最大的孩子）：")
    for w, d in widest_path(root):
        txt = label_of(w)
        mgr = w.winfo_manager() or "-"
        print(f"  {'  ' * d}{w.winfo_class():<12} 需求宽 {w.winfo_reqwidth():>5}px"
              f"  ({mgr})  {txt}")
    print("\n哪个顶层区块需要的最宽：")
    for ch in root.winfo_children():
        print(f"  {ch.winfo_class():<12} {ch.winfo_reqwidth():>5}px  {label_of(ch)}")
    root.destroy()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
