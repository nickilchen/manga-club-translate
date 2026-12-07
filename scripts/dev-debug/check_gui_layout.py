"""GUI 布局体检：找出「因为太宽/太高被窗口裁掉」的控件。

为什么需要这个：tkinter 的 `pack` / `grid` **都不会自动换行**，窗口既没有滚动条、
也不会报错 —— 控件一旦超出窗口范围，就静静地被裁掉，日志里没有任何痕迹。
踩过两次：
  · 识别引擎的五个单选项挤在一行里平铺，第 5 个「Umi-OCR」落到窗口右边界之外，
    用户的结论是「识别引擎里没加上 umi」，而读代码只会看到它明明在；
  · 「翻译」框的提示标签要 896px 宽（它按**自己**的宽度折行，和 `fill="x"` 成环），
    连窗口最小宽度 900 都顶不住；提示写得又长，整窗需求高被顶到 790px，
    而窗口默认只有 700px——`pack` 空间不足时从最后 pack 的挤，列表区被压到见底。

判据分两条（**宽度硬失败、高度按「谁被压」判**）：
  1. 任何控件的需求宽 > 窗口宽 → 右边界被裁，tkinter 不报错、也没滚动条 → 失败。
  2. 高度不足时，差额只能由「带滚动条的列表区」吸收（它排最后 pack，是设计上
     唯一允许被压的区块），且压完仍要留得住 MIN_LISTS 行左右；别的区块被压 → 失败。
     这一条不是靠推的：脚本会**实测每个顶层区块的 winfo_height() 和需求高做对比**，
     谁真的被压了一目了然 —— 这样连「pack 顺序被后人改回去了」也能当场发现。

用法（需要带 tkinter 的解释器，不能用托管的 3.13）：
    python debug/check_gui_layout.py --engine umi            # 只体检
    python debug/check_gui_layout.py --engine umi --shot     # 顺便截图
    python debug/check_gui_layout.py --all                   # 五个引擎都体检
    python debug/check_gui_layout.py --all --unaware         # 用「无缩放屏幕」的度量再体检一遍

⚠ `--unaware` 是**单进程只能选一次**的开关（Windows 每进程只认第一次 DPI 感知调用），
要和默认模式分两次跑。它存在的意义：本机是 125% 缩放，默认模式量的就是用户看到的那套；
而**100% 缩放的屏幕**上同一份代码的度量要小一圈（需求高 746 vs 835），用 `--unaware`
跑正好等价于那种屏幕 —— 两条都过才算真的过。

窗口尺寸不写死，从 App 自己设的 `geometry` / `minsize` 读 —— 免得改了窗口大小
却忘了改这里，体检照过。（App 把逻辑尺寸 1020x700 按 DPI 缩放换算成物理像素，
所以这里读到的就是真实物理窗口。）
"""
import sys
import tkinter as tk
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

ENGINES = ("vision", "ocr", "umi", "paddle", "ppocr")
# 被压之后列表区至少还得留这么高（约等于 3 行 + 表头）。列表区带滚动条，
# 少看几行只是不方便；再低就变成「看不见、以为坏了」了。
MIN_LISTS = 96


def _arg(name, default=""):
    if name in sys.argv:
        i = sys.argv.index(name)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return default


def _text_of(w) -> str:
    try:
        t = " ".join(str(w.cget("text")).split())
    except tk.TclError:
        return ""
    return (t[:30] + "…") if len(t) > 30 else t


def _scale(root=None) -> float:
    """截图时还要用的缩放比：本程序 DPI 感知后 Tk 与 `ImageGrab` 都在物理像素上，
    比值是 1.0；只有在**没设成 DPI 感知**的进程里才会出现 1.25 这种差异
    （那时 Tk 报逻辑像素、抓图是物理像素，按逻辑坐标抓只能抓到窗口左上部分 —— 踩过）。

    所以这里**自己量**、不预设：`ImageGrab.grab()` 整屏（物理）÷ `winfo_screenwidth()`
    （Tk 的坐标系）= 比值。两条弯路别走：把进程设成 DPI 感知来"对齐"坐标会连字体
    度量一起改掉；问 Windows 要缩放（`GetDpiForSystem` / `GetScaleFactorForDevice`）
    对非感知进程一律回 96，拿到的是假的 1.0。
    """
    try:
        from PIL import ImageGrab
        phys = ImageGrab.grab().size          # 整屏，物理像素
        if root is not None and phys[0] > 1:
            lw = root.winfo_screenwidth()
            if lw > 1:
                return phys[0] / lw
    except Exception:  # noqa: BLE001
        pass
    return 1.0


def containers(widget, depth=0, out=None):
    """收集「有几何管理器管着」的容器，供定位是哪一排撑破了窗口。"""
    if out is None:
        out = []
    try:
        mgr = widget.winfo_manager()
        if mgr in ("pack", "grid") and depth <= 2:
            out.append((depth, widget.winfo_class(), widget.winfo_reqwidth(),
                        widget.winfo_reqheight(), mgr, _text_of(widget)))
    except tk.TclError:
        return out
    for ch in widget.winfo_children():
        containers(ch, depth + 1, out)
    return out


def _geom(root) -> tuple:
    """从 App 自己设的 `geometry` 读默认窗口尺寸（别在体检脚本里另抄一份）。

    ⚠ 必须等窗口**真正 map 之后**才读得到：窗口没 map 时 `wm geometry` 返回的是
    `1x1+0+0`，拿它当「默认尺寸」就会去量一个 1x1 的窗口，报出一堆假问题。
    """
    root.deiconify()
    root.update()
    try:
        w, h = root.geometry().split("+")[0].split("x")
        if int(w) <= 1 or int(h) <= 1:
            raise ValueError("窗口还没 map 出来")
        return int(w), int(h)
    except Exception as e:  # noqa: BLE001
        print(f"（读窗口默认尺寸失败，退回 1020x700：{e}）")
        return 1020, 700


def check_one(root, app, w: int, h: int, name: str, floor: int, hard: bool) -> int:
    root.geometry(f"{w}x{h}")
    root.update_idletasks()
    root.update()
    rw, rh = root.winfo_reqwidth(), root.winfo_reqheight()
    bad = 0
    print(f"\n── {name}（{w}x{h}）：整窗需求 {rw}x{rh}"
          f"    宽 {'√' if rw <= w else '×'}   高 {'√' if rh <= h else '×'}")

    if rw > w:
        print(f"   ⚠ 右侧 {rw - w}px 被裁（tkinter 不会换行，也不报错）")
        for depth, cls, cw, ch, mgr, txt in sorted(
                [c for c in containers(root) if c[2] > w], key=lambda c: -c[2])[:5]:
            print(f"     {'·' * depth} {cls:<12} 需求宽 {cw:>5}px  ({mgr})  {txt}")
        bad += 1

    # 高度：实测每个顶层区块「实际分到多少」，而不是靠推
    short = rh - h
    if short <= 0:
        print(f"   （高度还有 {-short}px 余量；列表区会吃掉这部分）")
        return bad
    squeezed = []
    for ch in root.winfo_children():
        dh = ch.winfo_reqheight() - ch.winfo_height()
        if dh > 1:
            squeezed.append((_name_of(app, ch), ch.winfo_reqheight(),
                             ch.winfo_height(), dh))
    if not squeezed:
        # 差额还没落到具体区块上（窗口没真正缩到位时会这样），按布局来说不算失败
        print(f"   ⚠ 需求高比窗口高 {short}px，但实测没有区块被压 —— 可能窗口没缩下去")
        return bad
    for nm, req, got, dh in squeezed:
        is_list = nm == "列表区"
        if is_list and got >= MIN_LISTS:
            print(f"   √ 「{nm}」被压：需求 {req}px → 实际 {got}px（少 {dh}px），够看")
            continue
        if is_list and got >= floor:
            print(f"   · 「{nm}」被压：需求 {req}px → 实际 {got}px（少 {dh}px），"
                  f"低于 {MIN_LISTS}px 但还在 {floor}px 之上 —— 默认尺寸下不能这样")
            if hard:
                bad += 1
            continue
        print(f"   × 「{nm}」被压：需求 {req}px → 实际 {got}px（少 {dh}px）")
        if is_list:
            print(f"      ⚠ 列表区只剩 {got}px（< {floor}px），基本看不见了")
        else:
            print("      ⚠ 被压的不是列表区 —— pack 顺序（= 优先级）被人改了，"
                  "这一块会被挤到看不见")
        bad += 1
    return bad


def _name_of(app, widget) -> str:
    for nm, attr in (("列表区", "frm_lists"), ("日志区", "frm_log")):
        if getattr(app, attr, None) is widget:
            return nm
    return _text_of(widget) or widget.winfo_class()


def main() -> int:
    shot = "--shot" in sys.argv

    import manga18_gui as G

    # ⚠ 先设 DPI 感知，再建窗口 —— 和 main() 走同一条路。
    # 不这么做的话量的是**另一套界面尺寸**：本程序是 DPI 感知的，感知后 Tk 按真实 DPI
    # 算字体度量，125% 缩放下同一份代码的需求高从 746 变成 835。用不感知的那套当判据，
    # 会把真问题判成绿（踩过）。窗口尺寸也不用另算：App 自己已按缩放比换算过几何。
    # `--unaware` 则故意反着走一遍，用来模拟 100% 缩放的屏幕（见文件头说明）。
    if "--unaware" in sys.argv:
        sc = 1.0
        print("（故意不设 DPI 感知 —— 模拟 100% 缩放的屏幕）")
    else:
        sc = G.enable_dpi_awareness()
        print(f"（DPI 缩放 {sc:g}，"
              f"{'感知' if sc > 1 else '100% 缩放或无 DPI 差异'}）")

    root = tk.Tk()
    app = G.App(root)          # noqa: F841  只为把界面搭起来
    dw, dh = _geom(root)
    mw, mh = root.minsize()
    # 体检时一律换成指定的那条引擎：各引擎要显示的参数排、提示文字长度都不同，
    # 只测默认那条会漏掉「切到某某引擎之后被挤出窗口」这种问题。
    engines = ENGINES if "--all" in sys.argv else (_arg("--engine", "ocr"),)

    bad = 0
    for eng in engines:
        app.var_tr_engine.set(eng)
        app._on_engine()
        print(f"（体检引擎：{eng}）")
        # ⚠ 必须 deiconify + update 把窗口真正 map 出来再量：
        #   没 map 之前 `winfo_width()` 返回 1、控件也收不到 <Configure>，
        #   那些「跟着窗口宽度自动折行」的标签量出来全是假的（会偏低，把问题藏起来）。
        root.deiconify()
        root.update()
        bad += check_one(root, app, mw, mh, "最小尺寸", floor=40, hard=False)
        bad += check_one(root, app, dw, dh, "默认尺寸", floor=MIN_LISTS, hard=True)

    print()
    if bad:
        print(f"× {bad} 处会被裁 —— 必须修。")
    else:
        print("√ 两个尺寸、全部引擎下都没有内容被裁，被压的只有列表区。")

    if not shot:
        root.destroy()
        return 1 if bad else 0

    # 截图：回到默认尺寸停一下再抓，好让人看清
    root.geometry(f"{dw}x{dh}")
    root.attributes("-topmost", True)
    root.update()
    root.after(600, root.quit)
    root.mainloop()
    try:
        from PIL import ImageGrab
        sc = _scale(root)
        x, y = root.winfo_rootx(), root.winfo_rooty()
        w, h = root.winfo_width(), root.winfo_height()
        # 逻辑坐标 × 缩放比 = 物理像素（见 _scale 的说明）
        box = (int(x * sc), int(y * sc), int((x + w) * sc), int((y + h) * sc))
        dst = ROOT / "debug" / f"_gui_shot_{engines[0]}.png"
        ImageGrab.grab(box).save(dst)
        print(f"截图 -> {dst} 逻辑 {w}x{h}，物理 {box[2] - box[0]}x{box[3] - box[1]}"
              f"（缩放 {sc:g}）")
    except Exception as e:  # noqa: BLE001
        print(f"截图失败（不影响体检结论）：{type(e).__name__}: {e}")
    root.destroy()
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
