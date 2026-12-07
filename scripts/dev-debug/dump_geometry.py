"""量出主窗口每个顶层区块的**真实位置和高度**（窗口 map 之后），三种尺寸各量一遍。

和 `check_gui_layout.py` 的分工：
  · 体检脚本回答「有没有东西被裁、被压的是不是列表区」——是判据，给回归测试用；
  · 这个脚本回答「到底每个区块占了多少、落在哪个 y」——是显微镜，用来**看懂**
    为什么会那样。改完 pack 顺序/高度后想知道空间是怎么分的，看这个最直接。

为什么需要它：体检脚本比的是「需求高 vs 实际高」，只能说明**有**区块被压；
差额落在谁身上、压完谁掉到窗口外，得看真实的 y / height。
踩过的例子：只把「日志」的请求高度从默认改小，以为整窗就装得下了，
实际 pack 从最后 pack 的挤、被压的是日志自己 —— 真实的 y/height 一看就明白。

用法：
    python debug/dump_geometry.py            # 默认 umi 引擎
    python debug/dump_geometry.py ocr        # 指定引擎
"""
from __future__ import annotations

import sys
import tkinter as tk
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def dump(root, w: int, h: int, label: str) -> None:
    root.geometry(f"{w}x{h}")
    root.update_idletasks()
    root.update()
    print(f"\n=== {label}  窗口 {root.winfo_width()}x{root.winfo_height()} "
          f"（要求 {w}x{h}）===")
    print(f"整窗需求 {root.winfo_reqwidth()}x{root.winfo_reqheight()}")
    print(f"{'区块':<26}{'y':>6}{'高':>6}{'需求高':>8}{'底边':>7}  侧")
    over = 0
    for ch in root.winfo_children():
        try:
            nm = str(ch.cget("text"))[:24] or ch.winfo_class()
        except Exception:  # noqa: BLE001
            nm = ch.winfo_class()
        side = (ch.pack_info().get("side", "")
                if ch.winfo_manager() == "pack" else ch.winfo_manager())
        y, hh = ch.winfo_y(), ch.winfo_height()
        bottom = y + hh
        if bottom > root.winfo_height():
            over += 1
        print(f"{nm:<26}{y:>6}{hh:>6}{ch.winfo_reqheight():>8}{bottom:>7}  {side}")
    print(f"（客户区高度 {root.winfo_height()}；"
          f"底边超出客户区的区块：{over} 个）")


def main() -> int:
    engine = sys.argv[1] if len(sys.argv) > 1 else "umi"
    from manga18_gui import App, enable_dpi_awareness

    # 和 main() 走同一条路：先设 DPI 感知再建窗口（否则量的是另一套尺寸）
    sc = enable_dpi_awareness()
    root = tk.Tk()
    app = App(root)
    app.var_tr_engine.set(engine)
    app._on_engine()
    root.deiconify()
    root.update()
    print(f"引擎 {engine}  屏幕 {root.winfo_screenwidth()}x{root.winfo_screenheight()}"
          f"  DPI 缩放 {sc:g}")
    # 尺寸全部从 App 自己设的值推，别另抄一份（改了窗口忘了改这里就白量了）
    dw, dh = (int(v) for v in root.geometry().split("+")[0].split("x"))
    mw, mh = root.minsize()
    dump(root, mw, mh, "最小尺寸")
    dump(root, dw, dh, "默认尺寸")
    dump(root, dw, min(dh + 160, root.winfo_screenheight() - 40), "往高里拉一档")
    root.destroy()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
