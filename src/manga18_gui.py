#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
下载器 —— 桌面图形界面（tkinter）

依赖：Python 3.8+ 自带的标准库 + tkinter（Windows/macOS 官方安装包默认自带）
运行：python manga18_gui.py
"""

from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
import traceback
from pathlib import Path
from typing import List, Optional

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
except ImportError:  # pragma: no cover
    print("当前 Python 没有 tkinter，无法启动图形界面。\n"
          "· Windows/macOS：请用 python.org 的官方安装包重装 Python（勾选 tcl/tk）\n"
          "· 也可以直接用命令行版本：python manga18_dl.py --help")
    sys.exit(1)

sys.path.insert(0, str(Path(__file__).resolve().parent))
import manga18_dl as core  # noqa: E402
import nhentai_dl as nh  # noqa: E402

try:                                   # 翻译模块只依赖标准库，导入本身不需要 Pillow
    import manga18_translate as translator
except ImportError:                    # pragma: no cover
    translator = None                  # type: ignore[assignment]

UNCHECKED, CHECKED = "☐", "☑"


def _autowrap(label: "ttk.Label", root: "tk.Misc", floor: int = 700,
              margin: int = 56) -> None:
    """让标签跟着**窗口宽度**自动折行。

    为什么盯窗口、不盯标签自己：`fill="x"` 的标签，
    标签宽度 ← 父容器需求宽 ← 标签自己的需求宽（= min(文字宽, wraplength)）
    ← wraplength ← 标签宽度 —— 这是个**环**，没有不动点，稳定在哪取决于历史值。
    踩过：同一份代码在 900 和 1020 两个窗口尺寸下量出一模一样的 896px 需求宽，
    而窗口最小只有 900 —— 也就是说缩窄窗口不会让它折得更紧，右边照裁（tkinter 不报错）。
    盯窗口就把环打断了：窗口宽度由 wm 决定、不由内容决定，折行宽度是个**纯函数**。

    `floor` 是保底值，保证最小窗口（900）下标签也不会反过来把窗口撑破；
    所以调用前把 label 初始 `wraplength` 也设成 floor，第一帧就是安全的。

    只在值真的变了时才 configure —— 否则「改 wraplength → 高度变 → 又触发
    <Configure> → 又改 wraplength」会来回震荡。
    """
    def on_configure(event) -> None:
        # ⚠ 必须过滤 event.widget：Tk 的 bindtags 里每个控件都带**所属 toplevel** 这一级，
        #   所以在 root 上绑 <Configure> 会收到所有子孙的 Configure，不滤的话
        #   event.width 是某个子控件的宽度。
        if event.widget is not root:
            return
        want = max(floor, root.winfo_width() - margin)
        try:
            if int(label.cget("wraplength")) != want:
                label.configure(wraplength=want)
        except (tk.TclError, ValueError):
            pass
    root.bind("<Configure>", on_configure, add="+")


def _dpi_scale() -> float:
    """显示缩放比（100% → 1.0，125% → 1.25）。

    ⚠ 只有在**已经设过 DPI 感知**的进程里才问得到真值：Windows 对不感知的进程
    一律把 `GetDpiForSystem()` 报成 96（也就是 1.0）。所以调用顺序永远是
    先 `enable_dpi_awareness()`、再用本函数。
    """
    try:
        import ctypes
        dpi = int(ctypes.windll.user32.GetDpiForSystem())
        if dpi > 0:
            return dpi / 96.0
    except Exception:  # noqa: BLE001  非 Windows / 老系统
        pass
    return 1.0


def enable_dpi_awareness() -> float:
    """让 Windows 把本程序当 DPI 感知的，并返回显示缩放比。

    为什么要感知：不感知时 Windows 会把窗口**位图拉伸**到高分屏上，字是糊的
    （1536x864 的虚拟桌面其实是 1920x1080 物理屏，125% 缩放）。

    ⚠ 但感知之后**窗口尺寸必须跟着缩放**，这条踩过、代价不小：
    一旦感知，Tk 就按**真实 DPI** 算字体和控件度量，所有像素尺寸都变大
    （125% 下内容需要的高度从 746px 变成 835px），而 `geometry` 收的仍是**物理**像素。
    写死 `1020x700` 的话，物理窗口只有 700 高 —— 内容装不下，列表区被压到只剩一行。
    所以 App 里用 `_dpi_scale()` 把逻辑尺寸（1020x700）换算成物理像素。

    ⚠ **必须在建任何窗口之前调用**（Windows 每个进程只认第一次调用）。
    也正因为这样，体检脚本和测试都要走这条同一条路 —— 不走的话量出来的是**另一套**
    数字（不感知 746 / 感知 835），拿错的那套当判据会把真问题判成绿（踩过）。
    """
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass
    return _dpi_scale()


class App:
    def __init__(self, root: tk.Tk, container: "tk.Misc | None" = None,
                 log_fn: "Callable[[str], None] | None" = None) -> None:
        """构造界面。

        Args:
            root: Tk 根窗口（消息泵 / 退出都挂在它上面）
            container: 界面装到哪个容器里。**给了它就是「嵌入模式」** —— 不做
                标题/尺寸/关闭协议那些只有独立窗口才有的事，交给宿主去管；
                也不再挂自己那块日志（宿主的日志区已经在那儿了，重复占 95px）。
                统一界面（unified_gui.py）就是靠这个把整个面板原样嵌进标签页，
                从而和独立版共用同一份代码、永远不会两边功能脱节。
            log_fn: 嵌入模式下把日志转给宿主（在消息泵里调，所以一定在主线程）。
        """
        self.root = root
        self.container = container if container is not None else root
        self.embedded = container is not None
        self.external_log = log_fn
        if not self.embedded:
            root.title("漫画下载器 - manga18.club & nhentai.net")
            # 逻辑尺寸：宽 1020 / 高 700，最小 900x680（最小高度是「列表还剩得下几行」的下限）。
            # 高 700 是硬算出来的：七个横条的需求高合计约 746（不感知）/ 811（感知），
            # 中间那块带滚动条的列表区是唯一允许被压的区块，默认尺寸下要让它保住三行以上。
            # 屏幕 1080 物理高时窗口 875 仍然装得下。
            # ⚠ 乘以缩放比的原因见 `enable_dpi_awareness()`：DPI 感知后 Tk 的度量是物理像素，
            #   不换算的话 125% 屏上内容装不下。
            sc = _dpi_scale()
            root.geometry(f"{round(1020 * sc)}x{round(700 * sc)}")
            root.minsize(round(900 * sc), round(680 * sc))

        cfg = core.load_config()
        self.var_keyword = tk.StringVar()
        self.var_url = tk.StringVar()
        self.var_out = tk.StringVar(value=str(cfg.get("out_dir") or core.default_out_dir()))
        self.var_proxy = tk.StringVar(value=str(cfg.get("proxy") or ""))
        self.var_jobs = tk.IntVar(value=int(cfg.get("jobs") or 5))
        self.var_cbz = tk.BooleanVar(value=bool(cfg.get("cbz")))
        self.var_keep = tk.BooleanVar(value=bool(cfg.get("keep_images", True)))
        self.var_status = tk.StringVar(value="就绪。建议先把「输出目录」和「代理」设置好。")

        # 翻译：视觉模型（要 Key）
        self.var_provider = tk.StringVar(value=str(cfg.get("provider") or ""))
        self.var_api_base = tk.StringVar(value=str(cfg.get("api_base") or ""))
        self.var_api_key = tk.StringVar(value=str(cfg.get("api_key") or ""))
        self.var_model = tk.StringVar(value=str(cfg.get("model") or ""))
        # 翻译：本地 OCR 引擎（零成本，不需要 Key）
        self.var_tr_engine = tk.StringVar(
            value=(str(cfg.get("translate_engine") or "vision").lower()))
        self.var_ocr_lang = tk.StringVar(value=str(cfg.get("ocr_lang") or "auto"))
        self.var_mt = tk.StringVar(value=str(cfg.get("mt") or ""))
        self.var_paddle_token = tk.StringVar(value=str(cfg.get("paddle_token") or ""))
        self.var_paddle_model = tk.StringVar(
            value=str(cfg.get("paddle_model") or "PaddleOCR-VL-1.6"))
        self.var_ppocr_model = tk.StringVar(
            value=str(cfg.get("ppocr_model") or "PP-OCRv6"))
        # Umi-OCR 是另一个要单独启动的本机程序（免费开源、纯离线），
        # 它在 1224 端口暴露 HTTP 服务，所以这里只需要一个地址。
        self.var_umi_url = tk.StringVar(
            value=str(cfg.get("umi_url") or "http://127.0.0.1:1224"))
        self.var_umi_lang = tk.StringVar(value=str(cfg.get("umi_lang") or ""))
        # 共用
        self.var_tr_mode = tk.StringVar(value=str(cfg.get("translate_mode") or "overlay"))
        self.var_tr_jobs = tk.IntVar(value=int(cfg.get("translate_jobs") or 3))
        self.var_tr_cbz = tk.BooleanVar(value=bool(cfg.get("translate_cbz")))
        self.var_tr_recheck = tk.BooleanVar(value=False)
        self.var_no_sfx = tk.BooleanVar(value=bool(cfg.get("no_sfx")))

        self.msg_q: "queue.Queue[tuple]" = queue.Queue()
        self.stop_event = threading.Event()
        self.busy = False
        # 各引擎的「试一下」按钮都登记到这里，`probe_done` 一起恢复状态。
        # 别在消息处理里手抄一份清单 —— 以后加引擎时手抄的那份必漏，
        # 漏了的表现是按钮永远卡在「测试中」（功能断言还全绿）。
        self.probe_buttons: List[ttk.Button] = []
        self.manga: Optional[core.MangaInfo] = None
        self.chapters: List[core.Chapter] = []
        self.selected: set = set()
        self.pending_download: Optional[List[core.Chapter]] = None

        self._build_ui()
        self.root.after(80, self._pump)
        if not self.embedded:
            # 嵌入模式下由宿主管关闭，别抢它的 WM_DELETE_WINDOW
            self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        # 区块间距 3 而不是 4：七个横条每个上下各留一次，一共能省出 10 来像素 ——
        # 在这个「高度刚好卡在 700 线上」的界面上，这点余量正好够列表区多留一行。
        pad = {"padx": 6, "pady": 3}

        # ---- 搜索区 ----
        top = ttk.LabelFrame(self.container, text="1. 找漫画")
        top.pack(fill="x", **pad)
        row = ttk.Frame(top)
        row.pack(fill="x", padx=6, pady=6)
        ttk.Label(row, text="关键词搜索：").pack(side="left")
        e = ttk.Entry(row, textvariable=self.var_keyword)
        e.pack(side="left", fill="x", expand=True, padx=(0, 6))
        e.bind("<Return>", lambda _e: self.on_search())
        self.btn_search = ttk.Button(row, text="搜索", command=self.on_search)
        self.btn_search.pack(side="left")

        row2 = ttk.Frame(top)
        row2.pack(fill="x", padx=6, pady=(0, 6))
        ttk.Label(row2, text="或粘贴漫画地址：").pack(side="left")
        e2 = ttk.Entry(row2, textvariable=self.var_url)
        e2.pack(side="left", fill="x", expand=True, padx=(0, 6))
        e2.bind("<Return>", lambda _e: self.on_load())
        self.btn_load = ttk.Button(row2, text="读取章节目录", command=self.on_load)
        self.btn_load.pack(side="left")

        # ---- 中部：搜索结果 / 章节列表 ----
        mid = ttk.Panedwindow(self.container, orient="horizontal")
        # 对外留个名字：布局体检脚本（debug/check_gui_layout.py）要拿它当「被压时
        # 还剩多少」的基准，测试里也能直接引用，别再用局部变量名去猜。
        self.frm_lists = mid
        # ⚠ 这里**不 pack** —— 它的 pack 调用挪到 `_build_ui` 末尾了。
        # 理由：tkinter 的 pack 在空间不足时**从最后 pack 的那个开始挤**，pack 顺序
        # 就是「先牺牲谁」的优先级。列表区带滚动条，被挤小了只是少看几行；
        # 而「日志 / 进度条 / 操作按钮」被挤掉就是整块消失。所以要让**列表区排最后**，
        # 但视觉上它又必须在中上部 —— 中间的 `st` / `tr` 用 side="top"，
        # 底部的三块用 side="bottom" 倒着 pack，最后才轮到列表区吃掉剩下的空间。
        # 踩过：原来的顺序（列表区 → 设置区 → 翻译区 → 操作区 → 日志）让**日志排最后**，
        # 整窗需求高 797 > 默认 700，于是「日志」整块被挤没 —— 用户看不到任何进度输出。
        # 这两个列表是唯一两处 expand=True 的地方，它们的**请求高度**（`height=4`，
        # 不是默认的 10 行）决定了整窗够不够装；窗口拉大时它们照样长。

        left = ttk.LabelFrame(mid, text="搜索结果（双击载入章节）")
        mid.add(left, weight=2)
        self.tv_manga = ttk.Treeview(left, columns=("title",), show="headings",
                                     selectmode="browse", height=5)
        self.tv_manga.heading("title", text="漫画")
        self.tv_manga.column("title", width=280, anchor="w")
        sb1 = ttk.Scrollbar(left, orient="vertical", command=self.tv_manga.yview)
        self.tv_manga.configure(yscrollcommand=sb1.set)
        self.tv_manga.pack(side="left", fill="both", expand=True, padx=(4, 0), pady=4)
        sb1.pack(side="right", fill="y", pady=4)
        self.tv_manga.bind("<Double-1>", lambda _e: self.on_pick_manga())
        self.tv_manga.bind("<Return>", lambda _e: self.on_pick_manga())

        right = ttk.LabelFrame(mid, text="章节列表（点第一列勾选）")
        mid.add(right, weight=3)

        bar = ttk.Frame(right)
        bar.pack(fill="x", padx=4, pady=(4, 0))
        for txt, fn in (("全选", lambda: self._set_all(True)),
                        ("全不选", lambda: self._set_all(False)),
                        ("反选", self._invert),
                        ("最近 5 章", lambda: self._select_latest(5)),
                        ("最近 20 章", lambda: self._select_latest(20))):
            ttk.Button(bar, text=txt, width=9, command=fn).pack(side="left", padx=2)

        self.tv_ch = ttk.Treeview(right, columns=("sel", "num", "label"),
                                  show="headings", height=5)
        self.tv_ch.heading("sel", text="选")
        self.tv_ch.heading("num", text="章节号")
        self.tv_ch.heading("label", text="标题")
        self.tv_ch.column("sel", width=38, anchor="center", stretch=False)
        self.tv_ch.column("num", width=70, anchor="center", stretch=False)
        self.tv_ch.column("label", width=240, anchor="w")
        sb2 = ttk.Scrollbar(right, orient="vertical", command=self.tv_ch.yview)
        self.tv_ch.configure(yscrollcommand=sb2.set)
        self.tv_ch.pack(side="left", fill="both", expand=True, padx=(4, 0), pady=4)
        sb2.pack(side="right", fill="y", pady=4)
        self.tv_ch.bind("<Button-1>", self._on_ch_click)
        self.tv_ch.bind("<space>", lambda _e: self._toggle_focused())

        # ---- 设置区 ----
        st = ttk.LabelFrame(self.container, text="2. 下载设置")
        st.pack(fill="x", **pad)
        r1 = ttk.Frame(st)
        r1.pack(fill="x", padx=6, pady=(6, 2))
        ttk.Label(r1, text="输出目录：").pack(side="left")
        ttk.Entry(r1, textvariable=self.var_out).pack(side="left", fill="x", expand=True, padx=(0, 6))
        ttk.Button(r1, text="浏览…", command=self.on_browse).pack(side="left", padx=2)
        ttk.Button(r1, text="打开", command=self.on_open_out).pack(side="left")

        r2 = ttk.Frame(st)
        r2.pack(fill="x", padx=6, pady=(2, 6))
        ttk.Label(r2, text="代理（大陆访问本站一般需要）：").pack(side="left")
        ttk.Entry(r2, textvariable=self.var_proxy, width=26).pack(side="left", padx=(0, 12))
        ttk.Label(r2, text="并发：").pack(side="left")
        ttk.Spinbox(r2, from_=1, to=16, width=4, textvariable=self.var_jobs).pack(side="left", padx=(0, 12))
        ttk.Checkbutton(r2, text="打包 CBZ", variable=self.var_cbz).pack(side="left", padx=(0, 8))
        ttk.Checkbutton(r2, text="CBZ 后删除散图", variable=self.var_keep,
                        onvalue=False, offvalue=True).pack(side="left")

        ttk.Label(st, text="提示：代理示例 http://127.0.0.1:7890（Clash / v2rayN 的混合端口也填这个格式）",
                  foreground="#666").pack(anchor="w", padx=10, pady=(0, 6))

        # ---- 翻译区 ----
        tr = ttk.LabelFrame(self.container, text="3. 翻译（识图 + 译成中文）")
        tr.pack(fill="x", **pad)

        # 引擎选择放最上面：选了零成本的那几条路就完全不需要接口和密钥，
        # 下面那一排视觉模型的输入框得跟着灰掉，否则用户会以为还是必填。
        #
        # ⚠ 五个单选**必须分两行**。踩过：一开始五个挤在一行里 `side="left"` 平铺，
        # 总宽超过窗口（tkinter 不会自动换行），第 5 个「Umi-OCR」直接落到窗口外
        # 看不见 —— 功能明明加了，用户看到的却是「识别引擎里没有 umi」。
        # 用 grid 而不是两个 pack 行：这样第二排能跟第一排按列对齐，
        # 「识别引擎：」跨两行居中。分组按「要不要访问令牌」——
        # 上排三条不用，下排两条（PaddleOCR-VL / PP-OCRv6）共用同一个令牌。
        t0 = ttk.Frame(tr)
        t0.pack(fill="x", padx=6, pady=(6, 2))
        # 留个句柄：五个单选项是在循环里造的，没有名字，
        # 布局体检要靠这个容器把它们一个个量出来（「存在」不等于「看得见」）
        self.frm_engine = t0
        ttk.Label(t0, text="识别引擎：").grid(row=0, column=0, rowspan=2,
                                          sticky="nw", pady=(2, 0))
        engine_rows = (
            (0, (("视觉大模型（要 API Key）", "vision"),
                 ("本地 OCR（零成本，离线）", "ocr"),
                 ("Umi-OCR（零成本，本机）", "umi"))),
            (1, (("PaddleOCR-VL（零成本，在线）", "paddle"),
                 ("PP-OCRv6（零成本，在线）", "ppocr"))),
        )
        for row, items in engine_rows:
            for col, (text, val) in enumerate(items, start=1):
                ttk.Radiobutton(t0, text=text, value=val, variable=self.var_tr_engine,
                                command=self._on_engine).grid(
                    row=row, column=col, sticky="w", padx=(0, 10))
        self.lbl_engine = ttk.Label(t0, text="", foreground="#666")
        self.lbl_engine.grid(row=1, column=3, sticky="w")

        # 各引擎的参数排都塞进这一个容器，用固定行号 grid 排好 ——
        # 行号固定才能配合 `grid_remove()` 做「只显示当前引擎那几排」，
        # 换引擎时行序也不会乱（见 `_show_row`）。
        self.param_rows = ttk.Frame(tr)
        self.param_rows.pack(fill="x")
        self.param_rows.columnconfigure(0, weight=1)

        self.frm_vision = ttk.Frame(self.param_rows)
        self.frm_vision.grid(row=0, column=0, sticky="ew")
        t1 = ttk.Frame(self.frm_vision)
        t1.pack(fill="x", padx=6, pady=(2, 2))
        ttk.Label(t1, text="服务商：").pack(side="left")
        self.cb_provider = ttk.Combobox(t1, textvariable=self.var_provider, width=11,
                                        state="readonly",
                                        values=[""] + sorted(translator.PROVIDERS)
                                        if translator else [""])
        self.cb_provider.pack(side="left", padx=(0, 8))
        self.cb_provider.bind("<<ComboboxSelected>>", self._on_provider)
        ttk.Label(t1, text="模型：").pack(side="left")
        ttk.Entry(t1, textvariable=self.var_model, width=24).pack(side="left", padx=(0, 8))
        ttk.Label(t1, text="接口地址：").pack(side="left")
        ttk.Entry(t1, textvariable=self.var_api_base).pack(side="left", fill="x", expand=True)

        # API 密钥只跟视觉模型有关，所以放进 frm_vision，切引擎时整排一起灰掉
        t2 = ttk.Frame(self.frm_vision)
        t2.pack(fill="x", padx=6, pady=(2, 2))
        ttk.Label(t2, text="API 密钥：").pack(side="left")
        ttk.Entry(t2, textvariable=self.var_api_key, width=28,
                  show="*").pack(side="left", padx=(0, 12))

        # PaddleOCR-VL 那一排：只要令牌和模型名。
        # 令牌框就在这一排里，切到别的引擎时整排一起消失，
        # 免得用户以为换个引擎还要再填一次。
        self.frm_paddle = ttk.Frame(self.param_rows)
        self.frm_paddle.grid(row=1, column=0, sticky="ew")
        tp = ttk.Frame(self.frm_paddle)
        tp.pack(fill="x", padx=6, pady=(2, 2))
        ttk.Label(tp, text="访问令牌：").pack(side="left")
        ttk.Entry(tp, textvariable=self.var_paddle_token, width=34,
                  show="*").pack(side="left", padx=(0, 8))
        ttk.Label(tp, text="模型：").pack(side="left")
        ttk.Entry(tp, textvariable=self.var_paddle_model, width=20).pack(
            side="left", padx=(0, 8))
        self.btn_probe_paddle = ttk.Button(tp, text="试一下", width=8,
                                           command=self._on_probe_paddle)
        self.btn_probe_paddle.pack(side="left")
        self.probe_buttons.append(self.btn_probe_paddle)
        self.btn_probe_paddle.pack(side="left")

        # PP-OCRv6 那一排：和 PaddleOCR-VL 是同一个在线服务、同一个令牌。
        # 令牌框在这里**再放一个**（两个 Entry 绑同一个 StringVar，改哪个都一样），
        # 而不是「复用上面那排」。复用就得同时把 PaddleOCR-VL 那排也显示出来 ——
        # 那排里的「模型」是 PaddleOCR-VL 的模型名，对 ppocr 完全没用：
        # 多占 31px 高度（整窗高度本来就卡在 700 线上），还容易让人以为要填。
        self.frm_ppocr = ttk.Frame(self.param_rows)
        self.frm_ppocr.grid(row=2, column=0, sticky="ew")
        tq = ttk.Frame(self.frm_ppocr)
        tq.pack(fill="x", padx=6, pady=(2, 2))
        ttk.Label(tq, text="访问令牌：").pack(side="left")
        ttk.Entry(tq, textvariable=self.var_paddle_token, width=28,
                  show="*").pack(side="left", padx=(0, 8))
        ttk.Label(tq, text="PP-OCR 模型：").pack(side="left")
        ttk.Entry(tq, textvariable=self.var_ppocr_model, width=16).pack(
            side="left", padx=(0, 8))
        self.btn_probe_ppocr = ttk.Button(tq, text="试一下", width=8,
                                          command=self._on_probe_ppocr)
        self.btn_probe_ppocr.pack(side="left")
        self.probe_buttons.append(self.btn_probe_ppocr)

        # Umi-OCR 那一排：唯一需要用户先自己去装并启动一个程序的引擎，
        # 所以这里除了地址，还要给「怎么启动」和「试一下」的入口。
        self.frm_umi = ttk.Frame(self.param_rows)
        self.frm_umi.grid(row=3, column=0, sticky="ew")
        tu = ttk.Frame(self.frm_umi)
        tu.pack(fill="x", padx=6, pady=(2, 2))
        ttk.Label(tu, text="服务地址：").pack(side="left")
        ttk.Entry(tu, textvariable=self.var_umi_url, width=26).pack(
            side="left", padx=(0, 8))
        ttk.Label(tu, text="语言（可留空）：").pack(side="left")
        ttk.Entry(tu, textvariable=self.var_umi_lang, width=16).pack(
            side="left", padx=(0, 8))
        self.btn_probe_umi = ttk.Button(tu, text="试一下", width=8,
                                        command=self._on_probe_umi)
        self.btn_probe_umi.pack(side="left")
        self.probe_buttons.append(self.btn_probe_umi)

        # 本地 OCR 的语种下拉。korean/japan 会触发下载模型文件，
        # 所以提示里要写清楚，别让用户以为是卡住了。
        self.frm_ocr_lang = ttk.Frame(self.param_rows)
        self.frm_ocr_lang.grid(row=4, column=0, sticky="ew")
        t3 = ttk.Frame(self.frm_ocr_lang)
        t3.pack(fill="x", padx=6, pady=(2, 2))
        ttk.Label(t3, text="识别语种：").pack(side="left")
        self.cb_ocr_lang = ttk.Combobox(t3, textvariable=self.var_ocr_lang, width=8,
                                        values=["auto", "ch", "en", "korean", "japan"])
        self.cb_ocr_lang.pack(side="left", padx=(0, 10))

        # 免费翻译接口那一排：本地 OCR 和 PaddleOCR-VL 都要用（识别完都要翻中文），
        # 所以单独一个 Frame，跟着「是不是零成本引擎」走，不跟着具体哪个引擎走。
        self.frm_shared = ttk.Frame(self.param_rows)
        self.frm_shared.grid(row=5, column=0, sticky="ew")
        ts = ttk.Frame(self.frm_shared)
        ts.pack(fill="x", padx=6, pady=(2, 2))
        ttk.Label(ts, text="免费翻译接口：").pack(side="left")
        self.cb_mt = ttk.Combobox(ts, textvariable=self.var_mt, width=22,
                                  values=["", "tencent,mymemory", "tencent", "mymemory",
                                          "google", "lingva", "libretranslate"])
        self.cb_mt.pack(side="left", padx=(0, 10))
        ttk.Checkbutton(ts, text="不翻译拟声词",
                        variable=self.var_no_sfx).pack(side="left")

        tc = ttk.Frame(tr)
        tc.pack(fill="x", padx=6, pady=(2, 2))
        ttk.Label(tc, text="输出形式：").pack(side="left")
        for text, val in (("嵌字回图", "overlay"), ("译文脚本", "text"), ("两者都要", "all")):
            ttk.Radiobutton(tc, text=text, value=val,
                            variable=self.var_tr_mode).pack(side="left")
        ttk.Label(tc, text="并发：").pack(side="left", padx=(10, 0))
        ttk.Spinbox(tc, from_=1, to=8, width=4,
                    textvariable=self.var_tr_jobs).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(tc, text="中文版打包 CBZ",
                        variable=self.var_tr_cbz).pack(side="left", padx=(0, 8))
        ttk.Checkbutton(tc, text="忽略缓存重翻",
                        variable=self.var_tr_recheck).pack(side="left")

        # 初始折行宽度就取 floor（700），不取 980：这个值是「窗口还没 map 出来之前」
        # 整窗需求宽的来源，取 980 时需求宽会超过最小窗口 900 —— 用户一缩就把右边
        # 挤到窗口外（tkinter 不报错、也没有滚动条）。窗口显示出来以后 `_autowrap`
        # 会按**窗口实际宽度**放宽，所以大窗口下这段提示仍然占满一行，不白留右边。
        self.lbl_hint = ttk.Label(tr, text="", foreground="#666", wraplength=700,
                                  justify="left")
        self.lbl_hint.pack(anchor="w", fill="x", padx=10, pady=(0, 6))
        _autowrap(self.lbl_hint, self.root)
        self._on_engine()


        # ---- 操作区 ----
        act = ttk.Frame(self.container)
        self.btn_run = ttk.Button(act, text="下载勾选章节", command=self.on_download)
        self.btn_run.pack(side="left")
        self.btn_translate = ttk.Button(act, text="翻译勾选章节", command=self.on_translate)
        self.btn_translate.pack(side="left", padx=6)
        self.btn_stop = ttk.Button(act, text="停止", command=self.on_stop, state="disabled")
        self.btn_stop.pack(side="left", padx=6)
        self.btn_probe = ttk.Button(act, text="排查解析（probe）", command=self.on_probe)
        self.btn_probe.pack(side="left", padx=6)
        ttk.Label(act, textvariable=self.var_status).pack(side="left", padx=12)

        self.pb = ttk.Progressbar(self.container, mode="determinate", maximum=100)

        # ---- 日志 ----
        lg = ttk.LabelFrame(self.container, text="日志")
        self.frm_log = lg
        # 日志给 3 行 + 滚动条：它是「进度反馈」的落脚点，被挤掉就等于黑箱，
        # 但整窗高度有限（屏幕只有 864px），所以固定小高度、不参与伸展。
        self.txt = tk.Text(lg, height=3, wrap="word", state="disabled", background="#fbfbfb")
        sb3 = ttk.Scrollbar(lg, orient="vertical", command=self.txt.yview)
        self.txt.configure(yscrollcommand=sb3.set)
        self.txt.pack(side="left", fill="both", expand=True, padx=(4, 0), pady=4)
        sb3.pack(side="right", fill="y", pady=4)

        # ---- 统一 pack：这里的**顺序就是优先级**（空间不足时从最后一个开始挤）----
        # 上面每一段都只造控件、不 pack，就是为了把顺序集中在这一处，改起来不会漏。
        # 已 pack 的（`top` / `st` / `tr`）都是 side="top"，天然排在最前面；
        # 下面底部三块用 side="bottom" **倒着** pack（后 pack 的会在先 pack 的上面），
        # 视觉上从上到下正好是 操作按钮 → 进度条 → 日志；
        # 最后才 pack 列表区，让它在空间不足时第一个被压 —— 它带滚动条，压得起。
        # 嵌入模式下不挂自己这块日志：宿主的日志区就在下面，重复挂一份要多占 95px，
        # 而这点高度正好是章节列表能不能保住三行的差别。
        if not self.embedded:
            lg.pack(side="bottom", fill="x", **pad)
        self.pb.pack(side="bottom", fill="x", padx=10, pady=(0, 4))
        act.pack(side="bottom", fill="x", padx=6, pady=(2, 4))
        mid.pack(side="top", fill="both", expand=True, **pad)

        self.log("欢迎使用。步骤：搜索或粘贴地址 → 读取章节目录 → 勾选章节 → 下载。")
        self.log("提示：本工具仅供个人离线阅读使用，请勿传播或用于商业用途。")

    # ------------------------------------------------------------- 线程通信
    def log(self, msg: str) -> None:
        """工作线程也调它，所以只入队 —— 真正写控件在 `_pump` 里（主线程）"""
        self.msg_q.put(("log", msg))

    def _write_log(self, msg: str) -> None:
        if self.external_log is not None:
            self.external_log(msg)
        else:
            self._append_log(msg)

    def _pump(self) -> None:
        try:
            while True:
                kind, payload = self.msg_q.get_nowait()
                if kind == "log":
                    self._write_log(payload)
                elif kind == "status":
                    self.var_status.set(payload)
                elif kind == "progress":
                    done, total = payload
                    self.pb.configure(maximum=max(1, total), value=done)
                elif kind == "search_done":
                    self._fill_manga(payload)
                elif kind == "manga_done":
                    self._fill_chapters(payload)
                elif kind == "download_done":
                    self._on_download_done(payload)
                elif kind == "translate_done":
                    self._on_translate_done(payload)
                elif kind == "busy":
                    self._set_busy(payload)
                elif kind == "probe_done":
                    # 「试一下」那个按钮只在本地会改状态，所以不走 _set_busy，
                    # 免得把整个界面都锁住或解开。各引擎各有一个测试按钮，
                    # 一起恢复（只有被禁用的那个会真的变回去）。
                    for btn in self.probe_buttons:
                        try:
                            btn.configure(state="normal", text="试一下")
                        except tk.TclError:
                            pass
                elif kind == "error":
                    self._write_log("× " + payload)
                    messagebox.showerror("出错了", payload)
                    self._set_busy(False)
        except queue.Empty:
            pass
        self.root.after(80, self._pump)

    def _append_log(self, msg: str) -> None:
        self.txt.configure(state="normal")
        self.txt.insert("end", msg.rstrip() + "\n")
        self.txt.see("end")
        self.txt.configure(state="disabled")

    def _set_busy(self, busy: bool) -> None:
        self.busy = busy
        st = "disabled" if busy else "normal"
        for b in (self.btn_search, self.btn_load, self.btn_run, self.btn_probe,
                  self.btn_translate):
            b.configure(state=st)
        self.btn_stop.configure(state="normal" if busy else "disabled")

    # ------------------------------------------------------------- 后台执行
    def _snapshot(self) -> dict:
        """在主线程里把界面上的设置读成普通值。

        tkinter 的控件/变量只能主线程访问，工作线程里再去 get() 会直接报
        "main thread is not in main loop"，所以必须先快照再交给线程。
        """
        return {
            "proxy": self.var_proxy.get().strip(),
            "out_dir": self.var_out.get().strip(),
            "jobs": int(self.var_jobs.get() or 5),
            "cbz": bool(self.var_cbz.get()),
            "keep_images": bool(self.var_keep.get()),
            "api": {
                "provider": self.var_provider.get().strip(),
                "base": self.var_api_base.get().strip(),
                "key": self.var_api_key.get().strip(),
                "model": self.var_model.get().strip(),
                "mode": self.var_tr_mode.get().strip() or "overlay",
                "jobs": int(self.var_tr_jobs.get() or 3),
                "cbz": bool(self.var_tr_cbz.get()),
                "recheck": bool(self.var_tr_recheck.get()),
                "engine": self.var_tr_engine.get().strip().lower() or "vision",
                "ocr_lang": self.var_ocr_lang.get().strip() or "auto",
                "mt": self.var_mt.get().strip(),
                "no_sfx": bool(self.var_no_sfx.get()),
                "paddle_token": self.var_paddle_token.get().strip(),
                "paddle_model": self.var_paddle_model.get().strip(),
                "ppocr_model": self.var_ppocr_model.get().strip(),
                "umi_url": self.var_umi_url.get().strip(),
                "umi_lang": self.var_umi_lang.get().strip(),
            },
        }

    def _run_bg(self, fn, *a, **kw) -> None:
        def wrapper():
            try:
                fn(*a, **kw)
            except core.SiteError as e:
                self.msg_q.put(("error", str(e)))
            except Exception as e:  # noqa: BLE001
                # 翻译模块的可预期错误（密钥缺失、接口报错等）直接给原文，
                # 不要甩一大段 traceback 给用户看
                if translator is not None and isinstance(e, translator.TranslateError):
                    self.msg_q.put(("error", str(e)))
                else:
                    self.msg_q.put(("error", "未预期的错误：\n" + traceback.format_exc(limit=4)))
            finally:
                self.msg_q.put(("busy", False))

        self._set_busy(True)
        threading.Thread(target=wrapper, daemon=True).start()

    def _make_scraper(self, st: dict) -> core.Manga18:
        proxy = st.get("proxy", "")
        client = core.Client(proxy=proxy, log=self.log)
        if proxy:
            self.log(f"使用代理：{proxy}")
        return core.Manga18(client=client, log=self.log)

    def _save_cfg(self) -> None:
        core.save_config({
            "out_dir": self.var_out.get().strip(),
            "proxy": self.var_proxy.get().strip(),
            "jobs": int(self.var_jobs.get() or 5),
            "cbz": bool(self.var_cbz.get()),
            "keep_images": bool(self.var_keep.get()),
            "provider": self.var_provider.get().strip(),
            "api_base": self.var_api_base.get().strip(),
            "api_key": self.var_api_key.get().strip(),
            "model": self.var_model.get().strip(),
            "translate_mode": self.var_tr_mode.get().strip(),
            "translate_jobs": int(self.var_tr_jobs.get() or 3),
            "translate_cbz": bool(self.var_tr_cbz.get()),
            # 引擎 / 本地识别 / 免费翻译接口也要记住，否则下次开界面又变回视觉模型，
            # 用户还以为「零成本」那个选项是假的
                "translate_engine": self.var_tr_engine.get().strip().lower() or "vision",
            "ocr_lang": self.var_ocr_lang.get().strip() or "auto",
            "mt": self.var_mt.get().strip(),
            "no_sfx": bool(self.var_no_sfx.get()),
            # 令牌和模型名也记住 —— 让用户每次开界面都重填一遍令牌，
            # 那这个引擎等于不能用
            "paddle_token": self.var_paddle_token.get().strip(),
            "paddle_model": self.var_paddle_model.get().strip(),
            "ppocr_model": self.var_ppocr_model.get().strip(),
            # Umi-OCR 的地址/语言同理：不记住的话，用户换个端口每次都得重填
            "umi_url": self.var_umi_url.get().strip(),
            "umi_lang": self.var_umi_lang.get().strip(),
        })

    # ------------------------------------------------------------- 交互逻辑
    def on_search(self) -> None:
        kw = self.var_keyword.get().strip()
        if not kw:
            messagebox.showinfo("提示", "请先输入关键词。")
            return
        self._append_log(f"\n>>> 搜索：{kw}")
        self.tv_manga.delete(*self.tv_manga.get_children())
        self._run_bg(self._do_search, kw, self._snapshot())

    def _do_search(self, kw: str, st: dict) -> None:
        sc = self._make_scraper(st)
        items = sc.search(kw, limit=30)
        self.msg_q.put(("search_done", items))

    def _fill_manga(self, items: List[dict]) -> None:
        self.tv_manga.delete(*self.tv_manga.get_children())
        if not items:
            self.log("没有搜到结果。建议：换英文关键词；或直接在浏览器打开站点复制漫画主页地址粘贴到下面。")
            return
        for it in items:
            self.tv_manga.insert("", "end", iid=it["url"], values=(it["title"],))
        self.log(f"找到 {len(items)} 个结果，双击其中一条即可载入章节目录。")

    def on_pick_manga(self) -> None:
        sel = self.tv_manga.selection()
        if not sel:
            return
        self.var_url.set(sel[0])
        self.on_load()

    def on_load(self) -> None:
        url = self.var_url.get().strip()
        if not url:
            messagebox.showinfo("提示", "请先选中搜索结果，或粘贴漫画主页地址。")
            return
        if core.is_chapter_url(url):
            url = url.rsplit("/", 1)[0]
            self.var_url.set(url)
        self._append_log(f"\n>>> 读取章节目录：{url}")
        self.tv_ch.delete(*self.tv_ch.get_children())
        self._run_bg(self._do_load, url, self._snapshot())

    def _do_load(self, url: str, st: dict) -> None:
        sc = self._make_scraper(st)
        manga = sc.load_manga(url, with_chapters=True)
        self.msg_q.put(("manga_done", manga))

    def _fill_chapters(self, manga: core.MangaInfo) -> None:
        self.manga = manga
        self.chapters = list(manga.chapters)
        self.selected = set()
        self.tv_ch.delete(*self.tv_ch.get_children())
        if not self.chapters:
            self.log("没有解析到章节。可点「排查解析（probe）」看看页面结构。")
            return
        for c in self.chapters:
            self.tv_ch.insert("", "end", iid=str(c.number),
                              values=(UNCHECKED, core.fmt_chapter_number(c.number), c.label))
        self.log(f"《{manga.title}》共 {len(self.chapters)} 章。默认全选最近 5 章。")
        self._select_latest(5)

    def _set_ch_checked(self, num: float, flag: bool) -> None:
        iid = str(num)
        if not self.tv_ch.exists(iid):
            return
        self.tv_ch.set(iid, "sel", CHECKED if flag else UNCHECKED)
        if flag:
            self.selected.add(num)
        else:
            self.selected.discard(num)

    def _on_ch_click(self, event) -> None:
        iid = self.tv_ch.identify_row(event.y)
        if not iid:
            return
        col = self.tv_ch.identify_column(event.x)
        if col == "#1":  # 只有点第一列才切换勾选
            self._set_ch_checked(float(iid), float(iid) not in self.selected)
            return "break"
        return None

    def _toggle_focused(self) -> None:
        iid = self.tv_ch.focus()
        if iid:
            self._set_ch_checked(float(iid), float(iid) not in self.selected)

    def _set_all(self, flag: bool) -> None:
        for c in self.chapters:
            self._set_ch_checked(c.number, flag)

    def _invert(self) -> None:
        for c in self.chapters:
            self._set_ch_checked(c.number, c.number not in self.selected)

    def _select_latest(self, n: int) -> None:
        self._set_all(False)
        for c in self.chapters[-int(n):]:
            self._set_ch_checked(c.number, True)
        # 滚动到勾选处
        kids = self.tv_ch.get_children()
        if kids:
            self.tv_ch.see(kids[-1])

    def on_browse(self) -> None:
        d = filedialog.askdirectory(title="选择下载目录", initialdir=self.var_out.get() or str(Path.home()))
        if d:
            self.var_out.set(d)

    def on_open_out(self) -> None:
        d = Path(self.var_out.get().strip() or ".").expanduser()
        d.mkdir(parents=True, exist_ok=True)
        try:
            if sys.platform.startswith("win"):
                os.startfile(str(d))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(d)])
            else:
                subprocess.Popen(["xdg-open", str(d)])
        except Exception as e:  # noqa: BLE001
            messagebox.showinfo("无法打开目录", f"{d}\n{e}")

    def on_probe(self) -> None:
        url = self.var_url.get().strip()
        if not url:
            messagebox.showinfo("提示", "先把漫画地址填到下面的输入框。")
            return
        self._append_log(f"\n>>> 解析排查：{url}")
        self._run_bg(self._do_probe, url, self._snapshot())

    def _do_probe(self, url: str, st: dict) -> None:
        sc = self._make_scraper(st)
        dump = Path.cwd() / "debug"
        if not core.is_chapter_url(url):
            manga = sc.load_manga(url, with_chapters=True)
            self.log(f"标题：{manga.title}，章节数：{len(manga.chapters)}")
            if not manga.chapters:
                self.log("× 章节列表为空，页面结构可能变了。")
                return
            url = manga.chapters[-1].url
        self.log(f"测试章节：{url}")
        imgs, src = sc.chapter_images(url, dump_dir=dump)
        self.log(f"√ 解析成功（来源 {src}），共 {len(imgs)} 页：")
        for u in imgs[:5]:
            self.log("   " + u)

    def on_download(self) -> None:
        if not self.manga or not self.chapters:
            messagebox.showinfo("提示", "请先载入漫画的章节目录。")
            return
        chs = [c for c in self.chapters if c.number in self.selected]
        if not chs:
            messagebox.showinfo("提示", "还没有勾选任何章节。")
            return
        out = Path(self.var_out.get().strip() or str(core.default_out_dir())).expanduser()
        self._save_cfg()
        self._append_log(f"\n>>> 开始下载 {len(chs)} 章 → {out}")
        self.stop_event.clear()
        self._run_bg(self._do_download, chs, out, self._snapshot())

    def _do_download(self, chs: List[core.Chapter], out: Path, st: dict) -> None:
        sc = self._make_scraper(st)
        dl = core.Downloader(
            scraper=sc, out_root=out,
            jobs=int(st.get("jobs") or 5),
            make_cbz=bool(st.get("cbz")),
            keep_images=bool(st.get("keep_images", True)),
            log=self.log,
            on_progress=lambda done, total: self.msg_q.put(("progress", (done, total))),
        )
        results = []
        for i, ch in enumerate(chs, 1):
            if self.stop_event.is_set():
                self.log("已停止。")
                break
            self.msg_q.put(("status", f"({i}/{len(chs)}) 正在下载 {ch.label}"))
            res = dl.download_chapter(self.manga, ch)
            results.append(res)
            if res.error:
                self.log(f"  × {ch.label}：{res.error.splitlines()[0]}")
            elif res.fail:
                self.log(f"  △ {ch.label}：完成 {res.ok} 页，失败 {res.fail} 页（可重跑续传）")
            else:
                self.log(f"  √ {ch.label}：{res.ok} 页")
        self.msg_q.put(("download_done", results))

    def _on_download_done(self, results: List[core.ChapterResult]) -> None:
        pages = sum(r.ok for r in results)
        bad = [r for r in results if r.error or r.fail]
        self._append_log(f"\n本次完成 {len(results)} 章 / {pages} 页" + (f"，{len(bad)} 章有缺页" if bad else "，全部成功"))
        self.var_status.set("下载结束")
        self.pb.configure(value=0)
        if bad:
            messagebox.showwarning("部分失败",
                                   "以下章节有缺页，重新点一次「下载勾选章节」即可续传补齐：\n\n"
                                   + "\n".join(f"· {r.chapter.label}" for r in bad[:12]))
        else:
            messagebox.showinfo("完成", f"已下载 {len(results)} 章，共 {pages} 页。\n{self.var_out.get()}")

    # ------------------------------------------------------------------ 翻译
    def _on_provider(self, _event=None) -> None:
        """选中服务商预设后，自动把接口地址和模型填上。"""
        if translator is None:
            return
        name = self.var_provider.get()
        if name in translator.PROVIDERS:
            base, model = translator.PROVIDERS[name]
            self.var_api_base.set(base)
            if not self.var_model.get().strip() or self.var_model.get() in (
                    m for _b, m in translator.PROVIDERS.values()):
                self.var_model.set(model)

    def _set_kids(self, frame, on: bool) -> None:
        """整排控件一起启用/禁用。wm 管理器自己不会递归，得手动走一遍。"""
        for w in frame.winfo_children():
            try:
                w.configure(state=("normal" if on else "disabled"))
            except tk.TclError:
                pass                       # 有些控件没有 state 选项
            self._set_kids(w, on)

    def _show_row(self, frame, on: bool) -> None:
        """一整排参数：显示 / 隐藏，顺便把里面的控件启用 / 禁用。

        **为什么是隐藏而不只是灰掉**：tkinter 的窗口**没有滚动条**，内容一旦高过
        窗口，下面那部分就永远够不着 —— 不报错、日志里也没有任何痕迹。
        踩过：识别引擎加到第五个之后，「Umi-OCR」那一排的地址框和「试一下」按钮
        正好落在默认窗口下边之外；而**灰掉的排照样占着高度**，把有用的排往下挤。
        改成只留当前引擎那几排之后，五个引擎都能在默认窗口里直接操作。

        **为什么用 `grid_remove()` 而不是 `pack_forget()`**：`pack_forget()` 之后
        再 `pack()` 会把这一排**排到最后**，行序会乱（Umi-OCR 那排会跑到「免费翻译
        接口」下面去）。`grid_remove()` 记住原来的格子，重新 `grid()` 就回到原位。
        """
        self._set_kids(frame, on)
        if on:
            frame.grid()
        else:
            frame.grid_remove()

    def _on_engine(self) -> None:
        """切换识别引擎：只显示用得到的那几排，并换掉底下那句提示。

        五个引擎分五组控件：
          vision  → 服务商 / 模型 / 接口地址 / 密钥
          ocr     → 识别语种（RapidOCR 专有）
          paddle  → 令牌 / 模型
          ppocr   → 令牌（复用 paddle 那栏）/ 模型名
          umi     → 服务地址 / 语言（要用户自己先启动 Umi-OCR）
        而「免费翻译接口」那一排四个零成本引擎都要用（识别完都得翻中文），
        所以它跟着「是不是零成本引擎」走，不跟具体引擎走。
        """
        eng = self.var_tr_engine.get().strip().lower() or "vision"
        cheap = eng in ("ocr", "paddle", "ppocr", "umi")
        self._show_row(self.frm_vision, eng == "vision")
        self._show_row(self.frm_ocr_lang, eng == "ocr")
        # paddle / ppocr 各有一排**自洽**的参数（都带自己的令牌框），
        # 所以这里各显示各的，不再让 ppocr 借用 paddle 那排 —— 那排的「模型」是
        # PaddleOCR-VL 的模型名，对 ppocr 没用，白占高度还容易让人以为要填。
        self._show_row(self.frm_paddle, eng == "paddle")
        self._show_row(self.frm_ppocr, eng == "ppocr")
        self._show_row(self.frm_umi, eng == "umi")
        self._show_row(self.frm_shared, cheap)

        ready = ""
        if eng == "ocr":
            try:
                import manga18_ocr as _ocr
                if not _ocr.have_engine():
                    ready = "  ⚠ 本地引擎还没装"
            except ImportError:
                ready = "  ⚠ 缺少 manga18_ocr.py"
        elif eng in ("paddle", "ppocr") and not self.var_paddle_token.get().strip():
            ready = "  ⚠ 还没填访问令牌"
        elif eng == "umi":
            try:
                import manga18_umi as _um
            except ImportError:
                ready = "  ⚠ 缺少 manga18_umi.py"
            else:
                try:
                    # 就绪提示要「立刻」给结果：默认 3 次重试 + 退避会让界面
                    # 卡住一两秒，所以这里单次、短超时。真跑之前 on_translate
                    # 还会用正式参数再检查一遍。
                    _um.UmiEngine(_um.UmiOptions(
                        url=self.var_umi_url.get().strip() or _um.DEFAULT_URL,
                        timeout=0.6, retries=1),
                        log=lambda m: None).check_health()
                except _um.UmiError:
                    # 这里只是「探一下」给个提示，不弹窗也不拦人：
                    # 用户很可能就是打算先开界面、再去启动 Umi-OCR。
                    ready = "  ⚠ 没连上 Umi-OCR（要先启动它）"

        self.lbl_engine.configure(text=ready)
        # ⚠ 每条提示都**控制在两行以内**（约 105 字）。ttk.Label 不渲染 markdown，
        # 所以这里也不能用 `**加粗**`（会原样显示成星号）。
        # 踩过：提示写到四五行的长度时，「翻译」框的需求高从 180 涨到 238，
        # 加上下面各区块就把整窗顶到 790px —— 超出默认 700，列表区被压到只剩一行。
        # 详细说明留在 README 和「试一下」的输出里，提示只负责「选哪条、要什么条件」。
        if eng == "ocr":
            hint = ("本机 CPU 识别（RapidOCR）+ 免费翻译接口：不花钱、不要密钥，断网也能识别。"
                    "第一次选 korean / japan 会下载模型（约 20MB），英化和中文用自带模型。")
        elif eng == "paddle":
            hint = ("在线 PaddleOCR-VL：字比本机准，但要令牌、要联网。"
                    "它的框是版面区域级的 —— 整格是画面的页会一个文字块都不给，"
                    "那种页程序会自动改用本地识别兜底。")
        elif eng == "ppocr":
            hint = ("在线 PP-OCRv6：行级框，覆盖面最全（不会整页归零），字也比本机准。"
                    "和 PaddleOCR-VL 是同一个服务、同一个令牌，同样要联网。")
        elif eng == "umi":
            hint = ("本机运行的 Umi-OCR：免费开源、纯离线、不要令牌。"
                    "它是要自己装、自己启动的独立程序 —— 双击 Umi-OCR.exe，"
                    "确认「允许 HTTP 服务」是开的（默认开，端口 1224），再点右边「试一下」。"
                    "「语言」一栏填人话即可（English / 한국어），不知道有什么可选就点「试一下」看返回。")
        else:
            hint = ("走 OpenAI 兼容的视觉模型接口（通义千问 / 智谱 / 硅基流动 / Ollama 等都能接）。"
                    "密钥只写在本机的 manga18_config.json 里，不会外传。")
        self.lbl_hint.configure(text=hint)

    def _on_probe_paddle(self) -> None:
        """试一次在线识别。令牌填错时不该等到整章跑一半才发现。"""
        token = self.var_paddle_token.get().strip()
        if not token:
            messagebox.showinfo("提示", "先填访问令牌，再点「试一下」。")
            return
        self.btn_probe_paddle.configure(state="disabled", text="测试中")
        self._append_log("\n>>> 试一次 PaddleOCR-VL（提交一张自制小图）")

        def job():
            try:
                import manga18_paddleocr as pd
                o = pd.PaddleOptions(token=token,
                                     model=self.var_paddle_model.get().strip()
                                     or pd.DEFAULT_MODEL)
                msg = pd.PaddleEngine(o, log=self.log).probe()
                self.log("  " + msg)
            except Exception as e:  # noqa: BLE001
                self.log(f"  × 用不了：{e}")
            finally:
                # 按钮状态只能在主线程改，走和日志同一条队列
                self.msg_q.put(("probe_done", None))

        self._run_bg(job)

    def _on_probe_ppocr(self) -> None:
        """试一次 PP-OCRv6。和 PaddleOCR-VL 同一个服务、同一个令牌，
        只是提交的 model 不同 —— 令牌填错同样不该等整章跑一半才发现。"""
        token = self.var_paddle_token.get().strip()
        if not token:
            messagebox.showinfo("提示", "先填访问令牌，再点「试一下」。")
            return
        self.btn_probe_ppocr.configure(state="disabled", text="测试中")
        self._append_log("\n>>> 试一次 PP-OCRv6（提交一张自制小图）")

        def job():
            try:
                import manga18_ppocr as po
                o = po.PpOcrOptions(token=token,
                                    model=self.var_ppocr_model.get().strip()
                                    or po.DEFAULT_MODEL)
                msg = po.PpOcrEngine(o, log=self.log).probe()
                self.log("  " + msg)
            except Exception as e:  # noqa: BLE001
                self.log(f"  × 用不了：{e}")
            finally:
                # 按钮状态只能在主线程改，走和日志同一条队列
                self.msg_q.put(("probe_done", None))

        self._run_bg(job)

    def _on_probe_umi(self) -> None:
        """连一次本机 Umi-OCR。

        和另外两个在线引擎不同，这里最可能的情况是「那个程序根本没启动」，
        所以不要预先检查什么，直接连一次、把带「怎么启动」的原文打到日志上。
        """
        self.btn_probe_umi.configure(state="disabled", text="测试中")
        self._append_log("\n>>> 试一次 Umi-OCR（连一次本机服务）")

        def job():
            try:
                import manga18_umi as um
                o = um.UmiOptions(url=self.var_umi_url.get().strip() or um.DEFAULT_URL)
                msg = um.UmiEngine(o, log=self.log).probe()
                self.log("  " + msg)
            except Exception as e:  # noqa: BLE001
                self.log(f"  × 用不了：{e}")
            finally:
                self.msg_q.put(("probe_done", None))

        self._run_bg(job)

    def on_translate(self) -> None:
        if translator is None:
            messagebox.showerror("缺少模块",
                                 "找不到 manga18_translate.py，它需要和本文件放在同一目录。")
            return
        if not self.manga or not self.chapters:
            messagebox.showinfo("提示", "请先载入漫画的章节目录（第 1 步）。")
            return
        chs = [c for c in self.chapters if c.number in self.selected]
        if not chs:
            messagebox.showinfo("提示", "还没有勾选任何章节。点章节列表第一列打勾。")
            return

        if self.var_tr_mode.get() in ("overlay", "all") and not translator.have_pillow():
            if not messagebox.askokcancel(
                    "嵌字需要 Pillow",
                    "「嵌字回图」要把中文画回图上，需要 Pillow。\n\n"
                    "安装：pip install pillow\n"
                    "（不装也能用「译文脚本」模式）\n\n"
                    "现在改成「译文脚本」继续吗？"):
                return
            self.var_tr_mode.set("text")

        # 密钥只有视觉模型那条路才需要。两条零成本路径一个 Key 都不用，
        # 这时候还去要密钥，等于把「零成本」这条最主要的卖点堵死。
        eng = self.var_tr_engine.get().strip().lower()
        if eng == "ocr":
            try:
                import manga18_ocr as _ocr
            except ImportError:
                messagebox.showerror("缺少模块",
                                     "找不到 manga18_ocr.py，它需要和本文件放在同一目录。")
                return
            if not _ocr.have_engine():
                messagebox.showwarning(
                    "本地 OCR 引擎还没装",
                    "「本地识别」需要 rapidocr-onnxruntime，装一次以后就完全不花钱了：\n\n"
                    "  .venv\\Scripts\\python.exe -m pip install "
                    "-i https://pypi.tuna.tsinghua.edu.cn/simple rapidocr-onnxruntime\n\n"
                    "（直连 PyPI 会反复断流，务必带国内镜像）\n"
                    "也可以切成「PaddleOCR-VL」——那个不用装东西，只要有令牌。")
                return
        elif eng == "paddle":
            try:
                import manga18_paddleocr as _pd
            except ImportError:
                messagebox.showerror("缺少模块",
                                     "找不到 manga18_paddleocr.py，它需要和本文件放在同一目录。")
                return
            token = self.var_paddle_token.get().strip()
            if not token:
                messagebox.showinfo(
                    "提示",
                    "PaddleOCR-VL 是在线识别服务，需要一个访问令牌。\n\n"
                    "填进「访问令牌」后可以点右边「试一下」先验证，"
                    "确认能用了再整章跑。\n\n"
                    "不想用令牌？切成「本地 OCR」——那条路完全离线。")
                return
            try:
                _pd.PaddleEngine(
                    _pd.PaddleOptions(token=token,
                                      model=self.var_paddle_model.get().strip()
                                      or _pd.DEFAULT_MODEL),
                    log=lambda m: None).check_token()
            except _pd.PaddleError as e:
                messagebox.showerror("访问令牌有问题", str(e))
                return
        elif eng == "ppocr":
            # ppocr 和 paddle 是同一个在线服务、同一个令牌，所以走同一套检查。
            # ⚠ 这里曾经漏掉这个分支：ppocr 会掉进下面那个「还没填 API 密钥」的
            # 判断里被拦下 —— 明明令牌已经填好了，界面却一直要密钥。
            try:
                import manga18_ppocr as _pp
            except ImportError:
                messagebox.showerror("缺少模块",
                                     "找不到 manga18_ppocr.py，它需要和本文件放在同一目录。")
                return
            token = self.var_paddle_token.get().strip()
            if not token:
                messagebox.showinfo(
                    "提示",
                    "PP-OCRv6 是在线识别服务，需要一个访问令牌"
                    "（和 PaddleOCR-VL 是同一个令牌，共用上面那栏）。\n\n"
                    "不想用令牌？切成「本地 OCR」或「Umi-OCR」——那两条路完全离线。")
                return
            try:
                _pp.PpOcrEngine(
                    _pp.PpOcrOptions(token=token,
                                     model=self.var_ppocr_model.get().strip()
                                     or _pp.DEFAULT_MODEL),
                    log=lambda m: None).check_token()
            except _pp.PpOcrError as e:
                messagebox.showerror("访问令牌有问题", str(e))
                return
        elif eng == "umi":
            try:
                import manga18_umi as _um
            except ImportError:
                messagebox.showerror("缺少模块",
                                     "找不到 manga18_umi.py，它需要和本文件放在同一目录。")
                return
            # Umi-OCR 不需要令牌也不需要联网，唯一的门槛是「那个程序得先跑起来」。
            # 所以这里真去连一次，而不是只看配置里有没有填东西。
            try:
                _um.UmiEngine(
                    _um.UmiOptions(url=self.var_umi_url.get().strip() or _um.DEFAULT_URL),
                    log=lambda m: None).check_health()
            except _um.UmiError as e:
                messagebox.showerror("连不上 Umi-OCR", str(e))
                return
        elif not (self.var_api_key.get().strip()
                  or "127.0.0.1" in self.var_api_base.get()
                  or "localhost" in self.var_api_base.get()):
            messagebox.showinfo("提示",
                                "还没填 API 密钥。\n\n"
                                "点上面的「服务商」下拉框可以一键填好接口地址和模型，"
                                "再到对应平台申请一个密钥填进「API 密钥」即可。\n\n"
                                "不想用密钥？把「识别引擎」切成下面任意一个零成本引擎"
                                "（本地 OCR / PaddleOCR-VL / PP-OCRv6 / Umi-OCR）。")
            return

        self._save_cfg()
        self.stop_event.clear()
        name = {"ocr": "本地 OCR", "paddle": "PaddleOCR-VL",
                "ppocr": "PP-OCRv6", "umi": "Umi-OCR"}.get(eng, "视觉模型")
        self._append_log(f"\n>>> 翻译 {len(chs)} 章（{self.var_tr_mode.get()}，{name}）")
        self._run_bg(self._do_translate, chs, self._snapshot())

    def _do_translate(self, chs: List[core.Chapter], st: dict) -> None:
        t = translator
        assert t is not None
        api = st.get("api") or {}

        ac = t.load_api_config(
            {"provider": api.get("provider", ""), "api_base": api.get("base", ""),
             "model": api.get("model", ""), "api_key": api.get("key", "")},
            provider=api.get("provider", "") or "",
            overrides={"base": api.get("base") or None, "key": api.get("key") or None,
                       "model": api.get("model") or None})
        ac.proxy = st.get("proxy", "")

        engine = (api.get("engine") or "vision").strip().lower()
        client = None
        if engine == "ocr":
            self.log("识别引擎：本地 RapidOCR（跑在 CPU 上，不花钱）")
            if api.get("mt", "").strip():
                self.log(f"翻译接口链：{api['mt'].strip()}")
        elif engine == "paddle":
            self.log(f"识别引擎：PaddleOCR-VL（在线，模型 "
                     f"{(api.get('paddle_model') or 'PaddleOCR-VL-1.6').strip()}）")
            if api.get("mt", "").strip():
                self.log(f"翻译接口链：{api['mt'].strip()}")
        elif engine == "ppocr":
            self.log(f"识别引擎：PP-OCRv6（在线，模型 "
                     f"{(api.get('ppocr_model') or 'PP-OCRv6').strip()}）")
            if api.get("mt", "").strip():
                self.log(f"翻译接口链：{api['mt'].strip()}")
        elif engine == "umi":
            self.log(f"识别引擎：Umi-OCR（本机服务 "
                     f"{(api.get('umi_url') or 'http://127.0.0.1:1224').strip()}）")
            if api.get("mt", "").strip():
                self.log(f"翻译接口链：{api['mt'].strip()}")
        else:
            client = t.VisionClient(ac, log=self.log)
            client.check()              # 缺密钥会抛 TranslateError，界面直接弹出原文

        opt = t.TranslateOptions(
            mode=api.get("mode", "overlay"),
            render=t.RenderOptions(translate_sfx=not api.get("no_sfx", False)),
            jobs=int(api.get("jobs") or 3),
            overwrite=bool(api.get("recheck")),
            pack_cbz=bool(api.get("cbz")),
            engine=engine,
            ocr_lang=(api.get("ocr_lang") or "auto").strip() or "auto",
            paddle_token=(api.get("paddle_token") or "").strip(),
            paddle_model=(api.get("paddle_model") or "").strip(),
            ppocr_model=(api.get("ppocr_model") or "").strip(),
            umi_url=(api.get("umi_url") or "").strip(),
            umi_lang=(api.get("umi_lang") or "").strip(),
            mt_providers=(api.get("mt") or "").strip(),
        )
        fonts = None
        if opt.want_overlay:
            if not t.have_pillow():
                raise t.TranslateError("嵌字回图需要 Pillow：pip install pillow")
            fonts = t.FontBook(t.find_cjk_font())
            self.log(f"嵌字字体：{fonts.path}")
        if client is not None:
            self.log(f"翻译接口：{ac.endpoint}    模型：{ac.model}")

        out = Path(st.get("out_dir") or str(core.default_out_dir())).expanduser()
        root = out / core.safe_name(self.manga.title)
        scraper = self._make_scraper(st)

        tr_obj = t.Translator(
            client, ac, log=self.log,
            on_progress=lambda d, tot: self.msg_q.put(("progress", (d, tot))),
            stop_flag=self.stop_event.is_set)

        pages = blocks = 0
        failed: List[str] = []
        for i, ch in enumerate(chs, 1):
            if self.stop_event.is_set():
                self.log("已停止。")
                break
            folder = root / core.safe_name(ch.folder_name)

            if not core._has_images(folder):      # 没下过就先补下载
                self.msg_q.put(("status", f"({i}/{len(chs)}) 先下载 {ch.label}"))
                self.log(f"  · {ch.label} 还没下载，先补下载…")
                dl = core.Downloader(scraper=scraper, out_root=out,
                                     jobs=int(st.get("jobs") or 5),
                                     make_cbz=False, log=self.log)
                res = dl.download_chapter(self.manga, ch)
                if res.error or not core._has_images(folder):
                    self.log(f"  × {ch.label} 下载失败，跳过：{(res.error or '').splitlines()[0]}")
                    failed.append(ch.label)
                    continue

            self.msg_q.put(("status", f"({i}/{len(chs)}) 正在翻译 {ch.label}"))
            try:
                rep = tr_obj.translate_folder(folder, opt, fonts=fonts)
            except t.TranslateError as e:
                self.log(f"  × {ch.label}：{e}")
                failed.append(ch.label)
                continue
            if rep.error:
                self.log(f"  × {ch.label}：{rep.error}")
                failed.append(ch.label)
                continue

            pages += rep.ok_pages
            blocks += rep.blocks
            note = f"，{len(rep.failed)} 页失败" if rep.failed else ""
            self.log(f"  √ {ch.label}：{rep.ok_pages} 页 / {rep.blocks} 条译文{note}")
            for p in rep.failed[:3]:
                self.log(f"      · 第 {p.index} 页：{p.error.splitlines()[0]}")
            if rep.failed:
                failed.append(ch.label)

        self.msg_q.put(("translate_done", (len(chs), pages, blocks, failed)))

    def _on_translate_done(self, payload) -> None:
        total, pages, blocks, failed = payload
        self._append_log(f"\n翻译结束：{total - len(failed)}/{total} 章，"
                         f"{pages} 页，{blocks} 条译文")
        self.var_status.set("翻译结束")
        self.pb.configure(value=0)
        if failed:
            messagebox.showwarning("部分失败",
                                   "这些章节没翻完：\n\n" + "\n".join(f"· {x}" for x in failed[:12]))
        else:
            where = translator.OUT_DIR_NAME if translator else "_zh"
            messagebox.showinfo("完成",
                                f"已翻译 {total} 章，共 {blocks} 条译文。\n\n"
                                f"中文版在各章的 {where}/ 子目录里。")

    def on_stop(self) -> None:
        self.stop_event.set()
        self.log("正在停止…（当前这一页下载完就退出）")

    def _on_close(self) -> None:
        if self.busy and not messagebox.askokcancel("确认退出", "还有任务在跑，确定要退出吗？"):
            return
        self.stop_event.set()
        try:
            self._save_cfg()
        except Exception:  # noqa: BLE001
            pass
        self.root.destroy()

    def save_cfg(self) -> None:
        """给宿主用的存盘入口（嵌入模式下没人走 `_on_close`，配置也得存下来）"""
        try:
            self._save_cfg()
        except Exception:  # noqa: BLE001
            pass


def main() -> int:
    # ⚠ 必须在 tk.Tk() **之前**：Windows 每进程只认第一次 DPI 感知调用
    enable_dpi_awareness()

    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista")
    except tk.TclError:
        pass
    App(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
