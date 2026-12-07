#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
统一下载器 GUI - 支持 manga18.club 和 nhentai.net

依赖：Python 3.8+ 自带的标准库 + tkinter
运行：python unified_gui.py
"""

from __future__ import annotations

import os
import queue
import sys
import threading
import traceback
from pathlib import Path
from typing import Callable, List, Optional

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
except ImportError:  # pragma: no cover
    print("当前 Python 没有 tkinter，无法启动图形界面。\n"
          "· Windows/macOS：请用 python.org 的官方安装包重装 Python（勾选 tcl/tk）\n"
          "· 也可以直接用命令行版本：python manga18_dl.py / nhentai_dl.py")
    sys.exit(1)

sys.path.insert(0, str(Path(__file__).resolve().parent))
import manga18_dl as m18
import manga18_gui as gui
import nhentai_dl as nh
try:
    import manga_pipeline_gui as pl_gui
except Exception:  # noqa: BLE001  单文件缺了也别让整个窗口起不来
    pl_gui = None


# --------------------------------------------------------------------------
# DPI 支持
# --------------------------------------------------------------------------

def _dpi_scale() -> float:
    """显示缩放比（100% → 1.0，125% → 1.25）"""
    try:
        import ctypes
        dpi = int(ctypes.windll.user32.GetDpiForSystem())
        if dpi > 0:
            return dpi / 96.0
    except Exception:  # noqa: BLE001
        pass
    return 1.0


def enable_dpi_awareness() -> float:
    """让 Windows 把本程序当 DPI 感知的，并返回显示缩放比"""
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass
    return _dpi_scale()


# --------------------------------------------------------------------------
# manga18.club 标签页
# --------------------------------------------------------------------------

class Manga18Tab:
    """manga18.club 标签页

    整块界面直接复用 `manga18_gui.App` —— 五档识别引擎、翻译/嵌字、下载全在里面。
    ⚠ 这里曾经另写过一份「只有下载」的精简版，结果是：README 把统一界面当推荐入口，
    用户进来却找不到任何翻译功能（而独立版 `start_gui.bat` 里都有）。
    现在两边共用同一份代码，功能不可能再脱节；统一窗口的高度就是按这个面板的需求高定的。
    """

    def __init__(self, parent: ttk.Frame, msg_q: "queue.Queue", log_fn: Callable):
        self.frame = parent
        self.msg_q = msg_q
        self.log = log_fn
        # 日志转给宿主的日志区（面板自己那块在嵌入模式下不挂）
        self.app = gui.App(parent.winfo_toplevel(), container=parent, log_fn=log_fn)

    # 下面几个是给宿主和测试看的浅封装，别在这里复制任何业务逻辑
    @property
    def busy(self) -> bool:
        return self.app.busy

    @property
    def manga(self):
        return self.app.manga

    @property
    def chapters(self) -> List:
        return self.app.chapters

    @property
    def selected(self) -> set:
        return self.app.selected

    @property
    def tv_manga(self):
        return self.app.tv_manga

    @property
    def tv_ch(self):
        return self.app.tv_ch

    def save_cfg(self) -> None:
        """关窗时把面板里的设置存下来（嵌入模式下没人走 App 自己的 _on_close）"""
        self.app.save_cfg()



# --------------------------------------------------------------------------
# nhentai.net 标签页
# --------------------------------------------------------------------------

class NHentaiTab:
    """nhentai.net 下载标签页"""
    
    def __init__(self, parent: ttk.Frame, msg_q: "queue.Queue", log_fn: Callable):
        self.frame = parent
        self.msg_q = msg_q
        self.log = log_fn
        self.busy = False
        self.current_page = 1  # 当前页码
        self.current_query = ""  # 当前搜索关键词
        
        # 变量
        cfg = m18.load_config()
        self.var_query = tk.StringVar()
        self.var_proxy = tk.StringVar(value=str(cfg.get("proxy") or ""))
        self.var_out = tk.StringVar(value=str(cfg.get("out_dir") or m18.default_out_dir()).replace("Manga18", "nhentai_downloads"))
        self.var_jobs = tk.IntVar(value=int(cfg.get("jobs") or 4))
        self.var_cbz = tk.BooleanVar(value=bool(cfg.get("cbz")))
        self.var_debug = tk.BooleanVar(value=False)  # Debug 模式
        self.var_ids = tk.StringVar()
        self.var_page_info = tk.StringVar(value="第 1 页")
        self.var_jump = tk.StringVar()
        
        # 搜索历史：翻过的词存盘，下次进界面就在下拉里
        self.history = nh.SearchHistory()
        self.total_pages = 1
        self.pages_estimated = True
        
        self._build_ui()
    
    def _build_ui(self) -> None:
        pad = {"padx": 6, "pady": 3}
        
        # 搜索区
        top = ttk.LabelFrame(self.frame, text="1. 搜索本子")
        top.pack(fill="x", **pad)
        
        row1 = ttk.Frame(top)
        row1.pack(fill="x", padx=6, pady=6)
        ttk.Label(row1, text="搜索（支持标签）：").pack(side="left")
        # 用 Combobox 而不是 Entry：下拉里是搜过的历史，直接选就行
        self.cb_query = ttk.Combobox(row1, textvariable=self.var_query)
        self.cb_query.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.cb_query.configure(values=self.history.recent())
        self.cb_query.bind("<Return>", lambda _: self.on_search())
        self.btn_search = ttk.Button(row1, text="搜索", command=self.on_search)
        self.btn_search.pack(side="left")
        
        # 常用标签：省得每次手敲 tag:xxx
        row1b = ttk.Frame(top)
        row1b.pack(fill="x", padx=6, pady=(0, 6))
        ttk.Label(row1b, text="常用：").pack(side="left")
        self.cb_tags = ttk.Combobox(row1b, width=18, state="readonly",
                                    values=list(nh.COMMON_QUERIES))
        self.cb_tags.pack(side="left", padx=(0, 6))
        self.cb_tags.bind("<<ComboboxSelected>>", self._on_pick_tag)
        
        # 分页控制：上一页/下一页 + 直接跳页
        page_frame = ttk.Frame(top)
        page_frame.pack(fill="x", padx=6, pady=(0, 6))
        ttk.Label(page_frame, textvariable=self.var_page_info).pack(side="left", padx=(0, 10))
        self.btn_prev = ttk.Button(page_frame, text="◀ 上一页", width=10, 
                                    command=self.on_prev_page, state="disabled")
        self.btn_prev.pack(side="left", padx=2)
        self.btn_next = ttk.Button(page_frame, text="下一页 ▶", width=10,
                                    command=self.on_next_page, state="disabled")
        self.btn_next.pack(side="left", padx=2)
        ttk.Label(page_frame, text="跳到：").pack(side="left", padx=(10, 2))
        self.e_jump = ttk.Entry(page_frame, width=5, textvariable=self.var_jump)
        self.e_jump.pack(side="left")
        self.e_jump.bind("<Return>", lambda _: self.on_jump())
        self.btn_jump = ttk.Button(page_frame, text="跳转", width=6, command=self.on_jump)
        self.btn_jump.pack(side="left", padx=(2, 0))
        
        ttk.Label(top, text="提示：支持标签语法如 tag:english, artist:xxx",
                 foreground="#666").pack(anchor="w", padx=10, pady=(0, 6))
        
        # 搜索结果
        mid = ttk.LabelFrame(self.frame, text="搜索结果（双击复制ID）")
        mid.pack(fill="both", expand=True, **pad)
        
        self.tv_results = ttk.Treeview(mid, columns=("id", "title", "pages"),
                                      show="headings", height=10)
        self.tv_results.heading("id", text="ID")
        self.tv_results.heading("title", text="标题")
        self.tv_results.heading("pages", text="页数")
        self.tv_results.column("id", width=80, anchor="center")
        self.tv_results.column("title", width=500)
        self.tv_results.column("pages", width=60, anchor="center")
        sb = ttk.Scrollbar(mid, command=self.tv_results.yview)
        self.tv_results.configure(yscrollcommand=sb.set)
        self.tv_results.pack(side="left", fill="both", expand=True, padx=4, pady=4)
        sb.pack(side="right", fill="y", pady=4)
        self.tv_results.bind("<Double-1>", lambda _: self.on_copy_id())
        
        # 下载区
        dl = ttk.LabelFrame(self.frame, text="2. 下载设置")
        dl.pack(fill="x", **pad)
        
        r1 = ttk.Frame(dl)
        r1.pack(fill="x", padx=6, pady=6)
        ttk.Label(r1, text="画廊ID（多个用空格分隔）：").pack(side="left")
        e = ttk.Entry(r1, textvariable=self.var_ids)
        e.pack(side="left", fill="x", expand=True, padx=(0, 6))
        e.bind("<Return>", lambda _: self.on_download())
        
        r2 = ttk.Frame(dl)
        r2.pack(fill="x", padx=6, pady=(0, 6))
        ttk.Label(r2, text="输出目录：").pack(side="left")
        ttk.Entry(r2, textvariable=self.var_out, width=30).pack(side="left", padx=(0, 6))
        ttk.Button(r2, text="浏览", command=self._browse_out).pack(side="left", padx=(0, 10))
        
        r3 = ttk.Frame(dl)
        r3.pack(fill="x", padx=6, pady=(0, 6))
        ttk.Label(r3, text="代理：").pack(side="left")
        ttk.Entry(r3, textvariable=self.var_proxy, width=25).pack(side="left", padx=(0, 10))
        ttk.Label(r3, text="并发：").pack(side="left")
        ttk.Spinbox(r3, from_=1, to=16, width=4, textvariable=self.var_jobs).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(r3, text="打包CBZ", variable=self.var_cbz).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(r3, text="调试模式(保存HTML)", variable=self.var_debug).pack(side="left")
        
        # 操作按钮
        act = ttk.Frame(self.frame)
        act.pack(fill="x", **pad)
        self.btn_download = ttk.Button(act, text="下载", command=self.on_download)
        self.btn_download.pack(side="left", padx=6)
        # 失败页记录存在 输出目录/.nhentai_errors.json，重试只补这些页
        self.btn_retry = ttk.Button(act, text="重试失败页", command=self.on_retry)
        self.btn_retry.pack(side="left", padx=6)
        self.btn_list_fail = ttk.Button(act, text="查看失败清单", command=self.on_list_failures)
        self.btn_list_fail.pack(side="left", padx=6)
    
    def _browse_out(self) -> None:
        d = filedialog.askdirectory(title="选择输出目录")
        if d:
            self.var_out.set(d)
    
    def on_search(self, page: int = 1) -> None:
        query = self.var_query.get().strip()
        if not query:
            messagebox.showinfo("提示", "请先输入搜索关键词")
            return
        
        # 跳页时别越界：总页数是估算值时只挡下界（猜错会让人翻不到底）
        page = max(1, int(page))
        if not self.pages_estimated:
            page = min(page, self.total_pages)
        
        self.current_query = query
        self.current_page = page
        
        # 记历史 + 刷下拉（在按钮回调里，是主线程，可以碰控件）
        self.history.add(query)
        self.cb_query.configure(values=self.history.recent())
        
        self.log(f"搜索 nhentai.net: {query} (第{page}页)")
        self._run_bg(self._do_search, query, page)
    
    def on_prev_page(self) -> None:
        if self.current_page > 1:
            self.on_search(self.current_page - 1)
    
    def on_next_page(self) -> None:
        self.on_search(self.current_page + 1)
    
    def on_jump(self) -> None:
        """直接跳到指定页"""
        raw = self.var_jump.get().strip()
        if not raw.isdigit():
            messagebox.showinfo("提示", "页码要是数字")
            return
        page = int(raw)
        if page < 1:
            messagebox.showinfo("提示", "页码从 1 开始")
            return
        if not self.current_query:
            messagebox.showinfo("提示", "请先搜索，再跳页")
            return
        self.on_search(page)
    
    def _on_pick_tag(self, _event=None) -> None:
        """选了个常用标签就塞进搜索框（已有内容就接在后面）"""
        tag = self.cb_tags.get().strip()
        if not tag:
            return
        cur = self.var_query.get().strip()
        self.var_query.set(f"{cur} {tag}".strip())
    
    def _do_search(self, query: str, page: int) -> None:
        proxy = self.var_proxy.get().strip()
        client = m18.Client(proxy=proxy, log=self.log)
        # 缓存默认开着：翻回上一条不用重新请求
        nhentai = nh.NHentai(client=client, log=self.log, cache_ttl=300.0)
        sp = nhentai.search_page(query, page=page, limit=25)
        self.msg_q.put(("nh_search_done", (sp,)))
    
    def on_copy_id(self) -> None:
        sel = self.tv_results.selection()
        if not sel:
            return
        iid = sel[0]
        # 复制ID到输入框
        current = self.var_ids.get().strip()
        if current:
            self.var_ids.set(current + " " + iid)
        else:
            self.var_ids.set(iid)
        self.log(f"已添加ID: {iid}")
    
    def on_download(self) -> None:
        ids_str = self.var_ids.get().strip()
        if not ids_str:
            messagebox.showinfo("提示", "请先输入画廊ID")
            return
        
        # 解析ID列表
        ids = []
        for part in ids_str.split():
            gid = nh.extract_gallery_id(part)
            if gid:
                ids.append(gid)
        
        if not ids:
            messagebox.showwarning("警告", "未识别到有效的画廊ID")
            return
        
        self.log(f"开始下载 {len(ids)} 个画廊")
        self._run_bg(self._do_download, ids)
    
    def _make_downloader(self) -> "nh.NHentaiDownloader":
        """按界面上的设置造一个下载器（下载和重试共用同一套设置）"""
        proxy = self.var_proxy.get().strip()
        out_dir = Path(self.var_out.get().strip())
        jobs = int(self.var_jobs.get() or 4)
        cbz = bool(self.var_cbz.get())
        debug = bool(self.var_debug.get())
        
        client = m18.Client(proxy=proxy, log=self.log)
        nhentai = nh.NHentai(client=client, log=self.log)
        
        return nh.NHentaiDownloader(
            out_dir=out_dir,
            client=nhentai,
            jobs=jobs,
            cbz=cbz,
            keep_images=True,
            debug=debug,
            log=self.log
        )
    
    def on_retry(self) -> None:
        """重下之前失败的页"""
        ids_str = self.var_ids.get().strip()
        ids = []
        for part in ids_str.split():
            gid = nh.extract_gallery_id(part)
            if gid:
                ids.append(gid)
        
        if not ids:
            # 一个 ID 都没填 = 把记录里所有失败的都补一遍
            self.log("未指定ID，将重下记录里所有失败页")
        
        self.log(f"开始重试 {len(ids) if ids else '全部'} 个画廊的失败页")
        self._run_bg(self._do_retry, ids)
    
    def on_list_failures(self) -> None:
        """把失败清单打到日志里"""
        try:
            downloader = self._make_downloader()
            self.log(f"失败记录: {downloader.error_index.path}")
            for line in downloader.list_failures():
                self.log(line)
        except Exception as e:
            self.log(f"✗ 读取失败记录出错: {e}")
    
    def _do_retry(self, gallery_ids: List[int]) -> None:
        downloader = self._make_downloader()
        
        results = {}
        for gid in gallery_ids:
            results.update(downloader.retry_failed(gid))
        # 没给 ID 时把记录里剩下的都过一遍
        if not gallery_ids:
            for gid in downloader.error_index.gallery_ids():
                if gid not in results:
                    results.update(downloader.retry_failed(gid))
        
        if not results:
            self.log("没有可重试的失败记录")
        
        fixed = sum(1 for r in results.values() if r.fail == 0 and r.error == "")
        self.log(f"重试完成: {fixed}/{len(results)} 本已补齐")
        left = downloader.error_index.summary_lines()
        if left:
            self.log("还剩这些没下来:")
            for line in left:
                self.log(line)
        else:
            self.log("✓ 失败记录已清空")
        
        self.msg_q.put(("busy", False))
    
    def _do_download(self, gallery_ids: List[int]) -> None:
        out_dir = Path(self.var_out.get().strip())
        downloader = self._make_downloader()
        
        success = 0
        failed_ids: List[int] = []
        for gid in gallery_ids:
            result = downloader.download_gallery(gid)
            if result.success:
                success += 1
            else:
                failed_ids.append(gid)
        
        self.log(f"完成: {success}/{len(gallery_ids)} 个画廊下载成功")
        if failed_ids:
            self.log(f"失败记录已写入 {downloader.error_index.path}")
            for line in downloader.list_failures():
                self.log(line)
            self.log(f"补下这些页：在ID框里填 \"{' '.join(str(i) for i in failed_ids)}\"，"
                     f"然后点「重试失败页」（输出目录要填 {out_dir}）")
        if self.var_debug.get():
            self.log("调试文件已保存到 debug/ 目录")
        self.msg_q.put(("busy", False))
    
    def _run_bg(self, fn, *args) -> None:
        def wrapper():
            try:
                fn(*args)
            except Exception as e:
                self.msg_q.put(("error", f"nhentai: {e}"))
            finally:
                self.msg_q.put(("busy", False))
        
        self.msg_q.put(("busy", True))
        threading.Thread(target=wrapper, daemon=True).start()


# --------------------------------------------------------------------------
# 主应用
# --------------------------------------------------------------------------

class UnifiedApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        root.title("漫画下载器 - manga18.club & nhentai.net")
        
        sc = _dpi_scale()
        # 高度是按「manga18 那页嵌入完整面板」定的：面板需求高约 811 物理像素（125% 屏），
        # 加上标签条、底部状态栏和日志，1024x800 逻辑尺寸才装得下。
        # ⚠ 别把高度改回 720 —— 装不下时 tkinter 不报错，只会把列表区悄悄压扁。
        root.geometry(f"{round(1024 * sc)}x{round(800 * sc)}")
        root.minsize(round(900 * sc), round(720 * sc))
        
        self.msg_q: "queue.Queue[tuple]" = queue.Queue()
        
        # ⚠ pack 空间不足时**从最后装的开始挤**，所以顺序就是优先级：
        # 先 pack 底部（状态栏/进度条/日志，它们是「反馈的落脚点，挤掉等于黑箱」），
        # 再 pack 标签页 —— 内容区带滚动条，压得起。反过来写的话，被挤没的就是日志。
        self.notebook = ttk.Notebook(root)

        # manga18.club 标签页（整块嵌 `manga18_gui.App`，引擎 + 翻译都在里面）
        m18_frame = ttk.Frame(self.notebook)
        self.notebook.add(m18_frame, text="manga18.club (连载漫画)")
        self.m18_tab = Manga18Tab(m18_frame, self.msg_q, self.log)

        # nhentai.net 标签页
        nh_frame = ttk.Frame(self.notebook)
        self.notebook.add(nh_frame, text="nhentai.net (本子画廊)")
        self.nh_tab = NHentaiTab(nh_frame, self.msg_q, self.log)

        # 一键汉化标签页：选漫画 → 勾话 → 出成品。
        # 它不是「manga18 那页的重复」—— 那页是完整的下载器（五档引擎 + 一堆设置），
        # 这页只留一条最短路径：本地 manga-ocr 服务 + 一键出 CBZ/合集。
        self.pl_tab = None
        if pl_gui is not None:
            pl_frame = ttk.Frame(self.notebook)
            self.notebook.add(pl_frame, text="一键汉化 (选话出成品)")
            self.pl_tab = pl_gui.PipelineTab(pl_frame, self.msg_q, self.log, embed=True)
            self.pl_tab.pack(fill="both", expand=True)

        # 底部状态栏和日志
        bottom = ttk.Frame(root)
        bottom.pack(side="bottom", fill="x", padx=4, pady=(0, 4))
        
        # 状态栏
        status_frame = ttk.Frame(bottom)
        status_frame.pack(fill="x")
        self.var_status = tk.StringVar(value="就绪")
        ttk.Label(status_frame, textvariable=self.var_status).pack(side="left", padx=6)
        self.btn_stop = ttk.Button(status_frame, text="停止", state="disabled")
        self.btn_stop.pack(side="right", padx=6)
        
        # 进度条
        self.pb = ttk.Progressbar(bottom, mode="indeterminate")
        self.pb.pack(fill="x", pady=(4, 0))
        
        # 日志
        log_frame = ttk.LabelFrame(bottom, text="日志")
        log_frame.pack(fill="both", expand=True, pady=(4, 0))
        
        # 日志 4 行就够：manga18 那页自带一块日志，这里主要是给 nhentai 页看进度
        self.txt_log = tk.Text(log_frame, height=4, wrap="word", state="disabled",
                              background="#fbfbfb")
        sb = ttk.Scrollbar(log_frame, command=self.txt_log.yview)
        self.txt_log.configure(yscrollcommand=sb.set)
        self.txt_log.pack(side="left", fill="both", expand=True, padx=4, pady=4)
        sb.pack(side="right", fill="y", pady=4)
        
        # 标签页最后 pack：空间不足时第一个被压的是它（内容区带滚动条，压得起）
        self.notebook.pack(fill="both", expand=True, padx=4, pady=4)
        
        # 启动消息泵
        self.root.after(100, self._pump)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        
        self.log("欢迎使用统一下载器！")
        self.log("manga18.club：连载漫画，支持搜索、章节下载、翻译")
        self.log("nhentai.net：本子画廊，支持搜索、批量下载")
    
    def log(self, msg: str) -> None:
        self.txt_log.configure(state="normal")
        self.txt_log.insert("end", msg.rstrip() + "\n")
        self.txt_log.see("end")
        self.txt_log.configure(state="disabled")
    
    def _pump(self) -> None:
        try:
            while True:
                kind, payload = self.msg_q.get_nowait()
                
                if kind == "log":
                    self.log(payload)
                elif kind == "busy":
                    self._set_busy(payload)
                elif kind == "nh_search_done":
                    self._fill_nh_search(payload)
                elif kind == "error":
                    self.log(f"✗ {payload}")
                    messagebox.showerror("错误", payload)
                    self._set_busy(False)
        except queue.Empty:
            pass
        
        self.root.after(100, self._pump)
    
    def _set_busy(self, busy: bool) -> None:
        if busy:
            self.pb.start()
            self.var_status.set("忙碌中...")
        else:
            self.pb.stop()
            self.var_status.set("就绪")
    
    def _fill_nh_search(self, data: tuple) -> None:
        sp = data[0]
        page = sp.page
        results = sp.items
        tv = self.nh_tab.tv_results
        tv.delete(*tv.get_children())
        
        # 总页数：读不到就只能估算，显示时加个「约」
        self.nh_tab.total_pages = sp.total_pages
        self.nh_tab.pages_estimated = sp.estimated
        total = f"约 {sp.total_pages}" if sp.estimated else str(sp.total_pages)
        self.nh_tab.var_page_info.set(f"第 {page} / {total} 页")
        
        if not results:
            self.log(f"第{page}页：未找到结果")
            if page > 1:
                self.log("提示：可能已经超过最后一页了")
        else:
            for item in results:
                tv.insert("", "end", iid=str(item["id"]),
                         values=(item["id"], item["title"], item.get("pages", "?")))
            self.log(f"第{page}页：找到 {len(results)} 个结果（共 {total} 页）")
        
        # 上一页按钮
        self.nh_tab.btn_prev.configure(
            state="normal" if page > 1 else "disabled")
        # 下一页按钮：有真数就按真数；只有估算时按「这一页满了没」
        has_next = sp.has_next or (sp.estimated and len(results) >= 25)
        if not results:
            has_next = False
        self.nh_tab.btn_next.configure(state="normal" if has_next else "disabled")
    
    def _on_close(self) -> None:
        # manga18 那页是嵌进来的完整面板，它自己那一套设置由它自己存
        try:
            self.m18_tab.save_cfg()
        except Exception:  # noqa: BLE001
            pass
        if self.pl_tab is not None:
            try:
                self.pl_tab.save_cfg()
            except Exception:  # noqa: BLE001
                pass
        self.root.destroy()


# --------------------------------------------------------------------------
# 主函数
# --------------------------------------------------------------------------

def main() -> int:
    sc = enable_dpi_awareness()
    root = tk.Tk()
    app = UnifiedApp(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
