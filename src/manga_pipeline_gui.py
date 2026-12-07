#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键汉化界面：选漫画 → 勾话 → 直接出成品。

这是 `manga_pipeline.py` 的图形外壳，只做三件事：把「选」变成点鼠标、把进度
显示出来、把成品目录打开给用户看。真正的下载/翻译/打包逻辑一行都不在这里 ——
GUI 和命令行跑的是同一个 `Pipeline`，所以两边不可能跑出不一样的结果。

为什么单独开一个界面，而不是塞进 `manga18_gui`：
那个面板是「下载器 + 五档引擎设置」，功能全但步骤多（要先搜、再载目录、再勾、
再点下载、再点翻译）。这里要的是**一句话就出成品**，所以刻意只留一条路：
本地 manga-ocr 服务 + 一键汉化。想换引擎、想调提示词，回 `manga18_gui` 那个
标签页，那边的设置一个都没少。

单独运行：python manga_pipeline_gui.py
嵌入统一界面：`unified_gui.py` 里把它当第三个标签页挂上去。
"""

from __future__ import annotations

import json
import queue
import sys
import threading
import traceback
from pathlib import Path
from typing import Callable, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
except ImportError as e:  # pragma: no cover
    raise SystemExit("需要 tkinter（Windows 装 python 时勾上 tcl/tk）") from e

import manga18_dl as core            # noqa: E402
import manga18_translate as tr       # noqa: E402
import manga_pipeline as pipe        # noqa: E402

PAD = {"padx": 6, "pady": 3}
CFG_KEY = "pipeline"                 # 配置存进 manga18_dl 那个 config.json 里


class PipelineTab(ttk.Frame):
    """一个自洽的标签页：自带日志区、自带消息泵，嵌到任何 Notebook 里都能用。"""

    def __init__(self, parent: "tk.Misc", msg_q: Optional["queue.Queue"] = None,
                 log_fn: Optional[Callable[[str], None]] = None,
                 embed: Optional[bool] = None) -> None:
        super().__init__(parent)
        self._host_q = msg_q
        self._host_log = log_fn
        # 嵌进别人的 Notebook 时，日志区由宿主提供（宿主本来就有一块），
        # 这里再挂一块只会白占高度 —— 800px 高的统一窗口里，那一块正好是
        # 章节列表少显示 8 行的代价。
        self._embed = (log_fn is not None) if embed is None else bool(embed)
        self.q: "queue.Queue[tuple]" = queue.Queue()
        self.stop_event = threading.Event()
        self._busy = False
        self.info: Optional[core.MangaInfo] = None
        self.items: List[dict] = []
        self.chapters: List[core.Chapter] = []
        self.selected: set = set()

        self._init_vars()
        self._build_ui()
        self._load_cfg()
        self.after(120, self._pump)

    # -- 变量 ------------------------------------------------------------
    def _init_vars(self) -> None:
        self.var_keyword = tk.StringVar()
        self.var_url = tk.StringVar()
        self.var_range = tk.StringVar()
        self.var_out = tk.StringVar(value=str(core.default_out_dir()))
        self.var_proxy = tk.StringVar()
        self.var_cookie = tk.StringVar()
        self.var_jobs = tk.IntVar(value=3)
        self.var_local = tk.StringVar(value="http://127.0.0.1:8000")
        self.var_cbz = tk.BooleanVar(value=True)
        self.var_merge = tk.BooleanVar(value=True)
        self.var_keep = tk.BooleanVar(value=True)
        self.var_hq = tk.BooleanVar(value=False)
        self.var_status = tk.StringVar(value="就绪")

    # -- 界面 ------------------------------------------------------------
    def _build_ui(self) -> None:
        # 1. 找漫画
        top = ttk.LabelFrame(self, text="1. 找漫画（从 manga18.club 取）")
        top.pack(fill="x", **PAD)
        r1 = ttk.Frame(top)
        r1.pack(fill="x", padx=6, pady=(6, 2))
        ttk.Label(r1, text="关键词：").pack(side="left")
        e = ttk.Entry(r1, textvariable=self.var_keyword)
        e.pack(side="left", fill="x", expand=True, padx=(0, 6))
        e.bind("<Return>", lambda _e: self.on_search())
        self.btn_search = ttk.Button(r1, text="搜索", command=self.on_search)
        self.btn_search.pack(side="left")
        self.btn_browse = ttk.Button(r1, text="看列表", command=self.on_browse_list)
        self.btn_browse.pack(side="left", padx=(4, 0))

        r2 = ttk.Frame(top)
        r2.pack(fill="x", padx=6, pady=(0, 4))
        ttk.Label(r2, text="或粘地址：").pack(side="left")
        e2 = ttk.Entry(r2, textvariable=self.var_url)
        e2.pack(side="left", fill="x", expand=True, padx=(0, 6))
        e2.bind("<Return>", lambda _e: self.on_load())
        self.btn_load = ttk.Button(r2, text="读取话目录", command=self.on_load)
        self.btn_load.pack(side="left")

        mid = ttk.Panedwindow(self, orient="horizontal")
        mid.pack(fill="both", expand=True, **PAD)

        left = ttk.LabelFrame(mid, text="漫画（双击选中）")
        mid.add(left, weight=2)
        self.tv_manga = ttk.Treeview(left, columns=("title",), show="headings",
                                     selectmode="browse", height=4)
        self.tv_manga.heading("title", text="漫画")
        self.tv_manga.column("title", width=260, anchor="w")
        sb1 = ttk.Scrollbar(left, orient="vertical", command=self.tv_manga.yview)
        self.tv_manga.configure(yscrollcommand=sb1.set)
        self.tv_manga.pack(side="left", fill="both", expand=True, padx=(4, 0), pady=4)
        sb1.pack(side="right", fill="y", pady=4)
        self.tv_manga.bind("<Double-1>", lambda _e: self.on_pick_manga())
        self.tv_manga.bind("<Return>", lambda _e: self.on_pick_manga())

        right = ttk.LabelFrame(mid, text="话（点第一列勾选，这就是「选具体的话」）")
        mid.add(right, weight=3)
        bar = ttk.Frame(right)
        bar.pack(fill="x", padx=4, pady=(4, 0))
        for txt, fn in (("全选", lambda: self._set_all(True)),
                        ("全不选", lambda: self._set_all(False)),
                        ("反选", self._invert),
                        ("最近 5 话", lambda: self._select_latest(5)),
                        ("最近 20 话", lambda: self._select_latest(20))):
            ttk.Button(bar, text=txt, width=8, command=fn).pack(side="left", padx=2)
        ttk.Label(bar, text="  或填范围：").pack(side="left")
        e3 = ttk.Entry(bar, textvariable=self.var_range, width=16)
        e3.pack(side="left")
        ttk.Label(bar, text=" 如 3-8,12（优先于勾选）",
                  foreground="#666").pack(side="left")

        self.tv_ch = ttk.Treeview(right, columns=("sel", "num", "label"),
                                  show="headings", height=4)
        self.tv_ch.heading("sel", text="选")
        self.tv_ch.heading("num", text="话")
        self.tv_ch.heading("label", text="标题")
        self.tv_ch.column("sel", width=38, anchor="center", stretch=False)
        self.tv_ch.column("num", width=64, anchor="center", stretch=False)
        self.tv_ch.column("label", width=240, anchor="w")
        sb2 = ttk.Scrollbar(right, orient="vertical", command=self.tv_ch.yview)
        self.tv_ch.configure(yscrollcommand=sb2.set)
        self.tv_ch.pack(side="left", fill="both", expand=True, padx=(4, 0), pady=4)
        sb2.pack(side="right", fill="y", pady=4)
        self.tv_ch.bind("<Button-1>", self._on_ch_click)
        self.tv_ch.bind("<space>", lambda _e: self._toggle_focused())

        # 2. 设置
        st = ttk.LabelFrame(self, text="2. 输出设置")
        st.pack(fill="x", **PAD)
        s1 = ttk.Frame(st)
        s1.pack(fill="x", padx=6, pady=(6, 2))
        ttk.Label(s1, text="输出目录：").pack(side="left")
        ttk.Entry(s1, textvariable=self.var_out).pack(side="left", fill="x",
                                                      expand=True, padx=(0, 6))
        ttk.Button(s1, text="浏览…", command=self.on_browse_out).pack(side="left", padx=2)
        ttk.Button(s1, text="打开", command=self.on_open_out).pack(side="left")

        s2 = ttk.Frame(st)
        s2.pack(fill="x", padx=6, pady=(2, 2))
        ttk.Label(s2, text="代理：").pack(side="left")
        ttk.Entry(s2, textvariable=self.var_proxy, width=20).pack(side="left", padx=(0, 10))
        ttk.Label(s2, text="Cookie：").pack(side="left")
        ttk.Entry(s2, textvariable=self.var_cookie, width=18).pack(side="left", padx=(0, 10))
        ttk.Label(s2, text="并发：").pack(side="left")
        ttk.Spinbox(s2, from_=1, to=8, width=4, textvariable=self.var_jobs).pack(side="left")

        s3 = ttk.Frame(st)
        s3.pack(fill="x", padx=6, pady=(2, 6))
        ttk.Label(s3, text="汉化服务：").pack(side="left")
        ttk.Entry(s3, textvariable=self.var_local, width=26).pack(side="left", padx=(0, 4))
        self.btn_probe = ttk.Button(s3, text="测一下", width=7, command=self.on_probe_local)
        self.btn_probe.pack(side="left", padx=(0, 10))
        ttk.Checkbutton(s3, text="单话 CBZ", variable=self.var_cbz).pack(side="left")
        ttk.Checkbutton(s3, text="合集", variable=self.var_merge).pack(side="left", padx=6)
        ttk.Checkbutton(s3, text="保留原图", variable=self.var_keep).pack(side="left")
        ttk.Checkbutton(s3, text="极致精度（慢）", variable=self.var_hq).pack(side="left", padx=6)

        # 3. 动作 + 日志
        act = ttk.Frame(self)
        act.pack(fill="x", **PAD)
        self.btn_run = ttk.Button(act, text="一键汉化", command=self.on_run, width=14)
        self.btn_run.pack(side="left", padx=(6, 4))
        self.btn_stop = ttk.Button(act, text="停止", command=self.on_stop,
                                   state="disabled", width=8)
        self.btn_stop.pack(side="left")
        ttk.Label(act, textvariable=self.var_status, foreground="#555").pack(
            side="left", padx=10)
        self.pb = ttk.Progressbar(act, mode="determinate", length=220)
        self.pb.pack(side="right", padx=6)

        logf = ttk.LabelFrame(self, text="日志")
        self.txt_log: Optional[tk.Text] = None
        if self._embed:
            # 嵌入模式：日志直接进宿主的日志区（见 self.log）
            logf.destroy()
        else:
            # 日志不跟着窗口长：多出来的高度留给两个列表 —— 列表才是要反复看的东西
            logf.pack(fill="x", **PAD)
            self.txt_log = tk.Text(logf, height=6, wrap="word", state="disabled",
                                   background="#fbfbfb")
            sb3 = ttk.Scrollbar(logf, command=self.txt_log.yview)
            self.txt_log.configure(yscrollcommand=sb3.set)
            self.txt_log.pack(side="left", fill="both", expand=True, padx=4, pady=4)
            sb3.pack(side="right", fill="y", pady=4)

    # -- 日志与消息泵 -----------------------------------------------------
    def log(self, msg: str) -> None:
        self.q.put(("log", msg))
        if self._host_log:
            try:
                self._host_log(msg)
            except Exception:  # noqa: BLE001
                pass

    def _append(self, msg: str) -> None:
        if self.txt_log is None:
            return
        self.txt_log.configure(state="normal")
        self.txt_log.insert("end", str(msg).rstrip() + "\n")
        self.txt_log.see("end")
        self.txt_log.configure(state="disabled")

    def _pump(self) -> None:
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    self._append(payload)
                elif kind == "status":
                    self.var_status.set(str(payload))
                elif kind == "progress":
                    stage, done, total = payload
                    self.var_status.set(f"{stage} {done}/{total}")
                    self.pb.configure(maximum=max(1, total), value=done)
                elif kind == "manga":
                    self._fill_manga(payload)
                elif kind == "chapters":
                    self._fill_chapters(payload)
                elif kind == "done":
                    self._on_done(payload)
                elif kind == "error":
                    self._set_busy(False)
                    self.log(f"✗ {payload}")
                    messagebox.showerror("出错了", str(payload))
                elif kind == "busy":
                    self._set_busy(bool(payload))
        except queue.Empty:
            pass
        self.after(120, self._pump)

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        state = "disabled" if busy else "normal"
        for b in (self.btn_search, self.btn_browse, self.btn_load, self.btn_run,
                  self.btn_probe):
            b.configure(state=state)
        self.btn_stop.configure(state="normal" if busy else "disabled")
        if not busy:
            self.pb.configure(value=0)

    @property
    def busy(self) -> bool:
        return self._busy

    def _run_bg(self, fn, *a) -> None:
        self._set_busy(True)
        self.stop_event.clear()

        def wrap():
            try:
                fn(*a)
            except Exception as e:  # noqa: BLE001
                self.q.put(("error", f"{type(e).__name__}: {e}"))
                self.log(traceback.format_exc().strip().splitlines()[-1])

        threading.Thread(target=wrap, daemon=True).start()

    # -- 选漫画 ----------------------------------------------------------
    def on_search(self) -> None:
        kw = self.var_keyword.get().strip()
        if not kw:
            messagebox.showinfo("提示", "先填个关键词，比如 secret class")
            return
        self._run_bg(self._do_search, kw)

    def _do_search(self, kw: str) -> None:
        p = self._pipeline()
        self.q.put(("status", f"搜索 {kw} …"))
        items = p.search(kw)
        self.q.put(("manga", items))
        if not items:
            self.log("没搜到。换个关键词，或者直接把漫画主页地址粘到第二行。")

    def on_browse_list(self) -> None:
        self._run_bg(self._do_browse)

    def _do_browse(self) -> None:
        p = self._pipeline()
        self.q.put(("status", "读取站点列表…"))
        self.q.put(("manga", p.browse()))

    def _fill_manga(self, items: List[dict]) -> None:
        self.items = list(items or [])
        self.tv_manga.delete(*self.tv_manga.get_children())
        for i, it in enumerate(self.items):
            title = str(it.get("title") or "(无标题)")
            self.tv_manga.insert("", "end", iid=str(i), values=(title,))
        if self.items:
            first = self.tv_manga.get_children()[0]
            self.tv_manga.selection_set(first)
            self.tv_manga.focus(first)

    def on_pick_manga(self) -> None:
        sel = self.tv_manga.selection()
        if not sel:
            return
        idx = int(sel[0])
        if idx >= len(self.items):
            return
        url = str(self.items[idx].get("url") or "")
        if not url:
            messagebox.showinfo("提示", "这条结果没有地址，换一条或用关键词再搜。")
            return
        self.var_url.set(url)
        self.on_load()

    # -- 选话 ------------------------------------------------------------
    def on_load(self) -> None:
        url = self.var_url.get().strip()
        if not url:
            messagebox.showinfo("提示", "粘一个漫画主页地址，或在上面列表里双击一本。")
            return
        self._run_bg(self._do_load, url)

    def _do_load(self, url: str) -> None:
        p = self._pipeline()
        self.q.put(("status", "读取话目录…"))
        info = p.chapters(url)
        self.q.put(("chapters", info))

    def _fill_chapters(self, info: core.MangaInfo) -> None:
        self.info = info
        self.chapters = list(info.chapters)
        self.selected = set()
        self.tv_ch.delete(*self.tv_ch.get_children())
        for c in self.chapters:
            self.tv_ch.insert("", "end", iid=str(c.number),
                              values=("", core.fmt_chapter_number(c.number), c.label))
        # 默认勾最近 5 话：新读者基本都是从最新一话开始看的
        self._select_latest(5)
        self.var_status.set(f"《{info.title}》共 {len(self.chapters)} 话")

    def _select_latest(self, n: int) -> None:
        self._set_all(False)
        for c in self.chapters[:n]:
            self._set_one(c.number, True)

    def _set_one(self, num: float, flag: bool) -> None:
        iid = str(num)
        if not self.tv_ch.exists(iid):
            return
        vals = list(self.tv_ch.item(iid, "values"))
        vals[0] = "✔" if flag else ""
        self.tv_ch.item(iid, values=vals)
        if flag:
            self.selected.add(num)
        else:
            self.selected.discard(num)

    def _set_all(self, flag: bool) -> None:
        for c in self.chapters:
            self._set_one(c.number, flag)

    def _invert(self) -> None:
        cur = set(self.selected)
        for c in self.chapters:
            self._set_one(c.number, c.number not in cur)

    def _on_ch_click(self, event) -> None:
        if self.tv_ch.identify_region(event.x, event.y) != "cell":
            return
        if self.tv_ch.identify_column(event.x) != "#1":
            return
        iid = self.tv_ch.identify_row(event.y)
        if iid:
            self._set_one(float(iid), iid not in {str(n) for n in self.selected})

    def _toggle_focused(self) -> None:
        iid = self.tv_ch.focus()
        if iid:
            self._set_one(float(iid), iid not in {str(n) for n in self.selected})

    # -- 跑 --------------------------------------------------------------
    def _pipeline(self, stop: bool = True) -> pipe.Pipeline:
        o = pipe.PipelineOptions(
            out_dir=Path(self.var_out.get().strip() or str(core.default_out_dir())),
            proxy=self.var_proxy.get().strip(),
            cookie=self.var_cookie.get().strip(),
            engine="local",
            local_url=self.var_local.get().strip() or "http://127.0.0.1:8000",
            local_hq=bool(self.var_hq.get()),
            tr_jobs=int(self.var_jobs.get() or 3),
            pack_cbz=bool(self.var_cbz.get()),
            merge=bool(self.var_merge.get()),
            keep_images=bool(self.var_keep.get()),
        )
        return pipe.Pipeline(o, log=self.log,
                             on_progress=lambda s, d, t: self.q.put(("progress", (s, d, t))),
                             stop_flag=self.stop_event.is_set if stop else None)

    def on_run(self) -> None:
        if not self.info or not self.chapters:
            messagebox.showinfo("提示", "先选一本漫画、载入话目录（第 1 步）。")
            return
        rng = self.var_range.get().strip()
        picked: List[core.Chapter] = []
        if rng:
            try:
                picked = self._pipeline(stop=False).pick(self.info, rng)
            except ValueError as e:
                messagebox.showerror("范围不对", str(e))
                return
        else:
            picked = [c for c in self.chapters if c.number in self.selected]
        if not picked:
            messagebox.showinfo("提示", "还没勾任何话。点第一列打勾，或在右边填个范围。")
            return
        if not messagebox.askokcancel(
                "开始汉化",
                f"《{self.info.title}》\n"
                f"共 {len(picked)} 话：{core.fmt_chapter_number(picked[0].number)}"
                f" ~ {core.fmt_chapter_number(picked[-1].number)}\n\n"
                f"输出到：{self.var_out.get()}\n"
                f"引擎：本地 manga-ocr（{self.var_local.get()}）\n\n"
                "已下过的会自动跳过，中断了再点一次就续上。"):
            return
        self._run_bg(self._do_run, picked)

    def _do_run(self, picked: List[core.Chapter]) -> None:
        p = self._pipeline()
        # 先探活：服务没起来的话，与其等第一页超时，不如现在就说清楚怎么启动
        try:
            import manga_ocr_bridge as bridge
            bridge.LocalEngine(bridge.LocalOptions(url=p.opt.local_url)).check()
        except Exception as e:  # noqa: BLE001
            self.q.put(("error", f"本地汉化服务连不上：{e}"))
            return
        self.log(f"开始：{len(picked)} 话")
        rep = p.run(self.info, picked)
        self.q.put(("done", rep))

    def _on_done(self, rep: "pipe.PipelineReport") -> None:
        self._set_busy(False)
        self.var_status.set("完成")
        if rep.stopped:
            self.log("已停止。再点一次「一键汉化」会接着做没完成的。")
            return
        done = (rep.out_dir or Path(".")) / pipe.DONE_DIR
        msg = (f"完成 {len(rep.ok_chapters)}/{len(rep.outcomes)} 话，"
               f"{rep.pages} 页，{rep.blocks} 条译文。\n\n成品在：\n{done}")
        if rep.merged_cbz:
            msg += f"\n\n合集：{rep.merged_cbz.name}"
        if rep.failed_chapters:
            names = "\n".join("· " + o.chapter.label for o in rep.failed_chapters[:8])
            messagebox.showwarning("部分没成", msg + f"\n\n这些没成：\n{names}")
        else:
            messagebox.showinfo("好了", msg)

    def on_stop(self) -> None:
        self.stop_event.set()
        self.var_status.set("正在停止…")

    # -- 杂项 ------------------------------------------------------------
    def on_probe_local(self) -> None:
        url = self.var_local.get().strip() or "http://127.0.0.1:8000"

        def go():
            import manga_ocr_bridge as bridge
            eng = bridge.LocalEngine(bridge.LocalOptions(url=url), log=self.log)
            info = eng.check()
            self.log(f"√ 服务可用：{info}")
            try:
                res = eng.probe()
                self.log(f"√ 试翻一页：语种 {res['lang']}，{res['blocks']} 条，"
                         f"{res['elapsed']}s，样例 {res['sample']}")
            except Exception as e:  # noqa: BLE001
                self.log(f"· 服务在，但试翻失败（{type(e).__name__}: {e}）")
            self.q.put(("status", "服务可用"))

        self._run_bg(go)

    def on_browse_out(self) -> None:
        d = filedialog.askdirectory(initialdir=self.var_out.get() or ".")
        if d:
            self.var_out.set(d)

    def on_open_out(self) -> None:
        d = Path(self.var_out.get() or ".")
        if not d.is_dir():
            messagebox.showinfo("提示", f"目录还不存在：{d}")
            return
        try:
            if sys.platform.startswith("win"):
                import os
                os.startfile(str(d))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                import subprocess
                subprocess.Popen(["open", str(d)])
            else:
                import subprocess
                subprocess.Popen(["xdg-open", str(d)])
        except Exception as e:  # noqa: BLE001
            messagebox.showinfo("打不开", f"{d}\n{e}")

    # -- 配置 ------------------------------------------------------------
    def _load_cfg(self) -> None:
        try:
            cfg = (core.load_config() or {}).get(CFG_KEY) or {}
        except Exception:  # noqa: BLE001
            cfg = {}
        if not isinstance(cfg, dict):
            return
        self.var_out.set(str(cfg.get("out_dir") or self.var_out.get()))
        self.var_proxy.set(str(cfg.get("proxy") or ""))
        self.var_cookie.set(str(cfg.get("cookie") or ""))
        self.var_local.set(str(cfg.get("local_url") or self.var_local.get()))
        try:
            self.var_jobs.set(int(cfg.get("jobs") or 3))
        except (TypeError, ValueError):
            pass
        for var, key in ((self.var_cbz, "pack_cbz"), (self.var_merge, "merge"),
                         (self.var_keep, "keep_images"), (self.var_hq, "local_hq")):
            if key in cfg:
                var.set(bool(cfg[key]))

    def save_cfg(self) -> None:
        """关窗时调用。写进主程序那个 config.json 的 `pipeline` 段，不另开文件。"""
        try:
            cfg = core.load_config() or {}
            cfg[CFG_KEY] = {
                "out_dir": self.var_out.get().strip(),
                "proxy": self.var_proxy.get().strip(),
                "cookie": self.var_cookie.get().strip(),
                "local_url": self.var_local.get().strip(),
                "jobs": int(self.var_jobs.get() or 3),
                "pack_cbz": bool(self.var_cbz.get()),
                "merge": bool(self.var_merge.get()),
                "keep_images": bool(self.var_keep.get()),
                "local_hq": bool(self.var_hq.get()),
            }
            core.save_config(cfg)
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------
# 独立窗口
# --------------------------------------------------------------------------

def main() -> int:
    root = tk.Tk()
    root.title("漫画一键汉化 - manga18.club")
    root.geometry("1080x820")
    root.minsize(900, 700)
    tab = PipelineTab(root)
    tab.pack(fill="both", expand=True)

    def on_close():
        tab.save_cfg()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
