# -*- coding: utf-8 -*-
"""
回归测试（离线，不访问真实站点）

用法：python tests/test_all.py

原理：起一个本地 HTTP 服务，按照 manga18.club 的页面结构返回假数据，
      然后跑通「搜索 -> 章节目录 -> 下载 -> 打包 CBZ -> 续传」全流程，
      以及 tkinter 界面的完整交互链路。

站点改版时，改这里的假页面就能重放问题；如果真实站点解析失败，
先用 `python manga18_dl.py probe <地址>` 导出真实 HTML，再对照调整解析代码。
"""

from __future__ import annotations

import base64
import http.server
import json
import shutil
import socketserver
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import manga18_dl as core  # noqa: E402

PORT = 8731
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000a49444154789c63000100000500010d0a2db40000000049454e44ae426082"
) + b"\x00" * 60   # 补零到 200 字节，满足大小校验

DETAIL = """<html><head><title>Demo Manga - Read Online</title>
<meta property="og:image" content="http://127.0.0.1:%(port)d/manga/demo/cover/cover_thumb_2.webp"></head>
<body><h1>Demo Manga</h1>
<div class="list">
 <a href="/manhwa/demo/chapter-11">Chapter 11 <img src="/flag/en.png"></a>
 <a href="/manhwa/demo/chapter-12">Chapter 12</a>
 <a href="/manhwa/demo/chapter-13">Chapter 13</a>
 <a href="/manhwa/demo/chap-273">Chapter 273</a>
 <a href="/manhwa/demo/134">Chapter 134</a>
 <a href="/manhwa/demo/148-5">Chapter 148.5</a>
 <a href="/manhwa/demo/chapter-11">Chapter 11</a>
 <a href="/manhwa/other/chapter-1">别的漫画</a>
</div></body></html>"""

# 故意混用三种图片写法：懒加载属性 / 协议相对地址 / 内联 JS 转义斜杠
# 并且塞进 40 张「相关漫画」缩略图 —— 这是真实踩过的坑：粗筛挡不住它们，
# 必须靠「目录 + 连续编号 + 章节地址比对」才能只切出正文那 4 页
_READER_HEAD = """<html><head><title>Demo Manga - Chapter 11</title></head><body>
<h1>Demo Manga</h1>
<img src="/static/logo.png">
<div class="reading-content">
 <img class="lazyload" data-src="/manga/demo/chapter-11/001.jpg">
 <img class="lazyload" data-src="/manga/demo/chapter-11/002.jpg">
 <img src="//127.0.0.1:%(port)d/manga/demo/chapter-11/003.webp">
</div>
<script>window.__DATA__ = {"images":["\\/manga\\/demo\\/chapter-11\\/004.jpg"]};</script>
<div class="related">
"""
_READER_TAIL = """</div></body></html>"""

READER = _READER_HEAD + "".join(
    f'<a href="/manhwa/other-{i}"><img data-src="/manga/other-{i}/thumb/1.webp"></a>'
    for i in range(1, 41)
) + _READER_TAIL

# ---- 本站真实形态（chapter-12 用）------------------------------------------
# 阅读容器是空的，内页地址 Base64 编码在 slides_p_path 数组里，
# 页面还挂着 379 张推荐位缩略图。这是真正的线上结构。
PAGES_12 = [f"/manga/demo/chapters/chapter-12/{i:02d}.jpg" for i in range(1, 13)]
_READER_B64_JUNK = "".join(
    f'<a href="/manhwa/other-{i}"><img class="lazy" data-src="/manga/other-{i}/thumb/1.webp"></a>'
    for i in range(1, 380)
)
READER_B64 = (
    '<html><head><title>Demo Manga - Chapter 12</title></head><body>'
    '<div class="chapter_boxImages" id="chapter_boxImages"></div>'
    + _READER_B64_JUNK
    + "<script>var slides_page;var slides_p_path = ["
    + ",".join('"' + base64.b64encode(("http://127.0.0.1:%d" % PORT + u).encode()).decode() + '"'
               for u in PAGES_12)
    + ",];</script></body></html>"
)

# ---- 页面什么都不给（chapter-13 用）---------------------------------------
# 没有 Base64、没有明文地址，只能靠 HEAD 探测 CDN 目录规律找出来。
PAGES_13 = [f"/manga/demo/chapters/chapter-13/{i:02d}.jpg" for i in range(1, 8)]
READER_BARE = (
    '<html><head><title>Demo Manga - Chapter 13</title></head><body>'
    '<div class="chapter_boxImages" id="chapter_boxImages"></div>'
    "</body></html>"
)

# 图片路由：只认真实存在的那些，其余一律 404 —— 这样 CDN 探测才能正常收敛
def image_routes():
    paths = set(PAGES_12) | set(PAGES_13) | {
        "/manga/demo/chapter-11/001.jpg", "/manga/demo/chapter-11/002.jpg",
        "/manga/demo/chapter-11/003.webp", "/manga/demo/chapter-11/004.jpg",
        "/manga/demo/cover/cover_thumb_2.webp", "/static/logo.png", "/flag/en.png",
    }
    for i in range(1, 380):
        paths.add(f"/manga/other-{i}/thumb/1.webp")
    return paths


IMAGE_PATHS = image_routes()


_PAGE_PNG_CACHE: dict = {}


def page_png(path: str) -> bytes:
    """每张图返回**内容各不相同、且尺寸像真实漫画页**的 PNG。

    两个都不能省：
    · 内容必须不同 —— 翻译结果按「图片内容哈希」缓存，内容一样就会被判成同一页
      复用。假站点若对所有图片返回同一份字节，整本漫画会被折叠成一次接口调用，
      断言接口调用次数就完全对不上了。
    · 尺寸必须像样 —— 模型的坐标框是相对整页给的，图片只有 1×1 时换算出来是空框，
      译文会被整批丢掉（表现出来就是「有嵌字图、但 0 条译文」这种很迷惑的结果）。

    注意文件头始终是 PNG —— `.webp` 结尾的地址也返回 PNG 字节，
    这正好继续验证「按文件头而不是后缀判断格式」。
    """
    if path in _PAGE_PNG_CACHE:
        return _PAGE_PNG_CACHE[path]
    seed = sum(path.encode("utf-8")) % 24          # 每页底色差一点点，内容即不同
    blob = solid_png(400, 360, (252 - seed * 4, 250 - seed * 3, 248 - seed * 2))
    _PAGE_PNG_CACHE[path] = blob
    return blob

SEARCH_JSON = json.dumps({"status": 1, "data": [
    {"title": "Demo Manga", "slug": "demo", "cover": "/manga/demo/cover/cover_thumb_2.webp"},
    {"title": "Secret Class", "url": "/manhwa/secret-class"}]})


class FakeSite(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, body: bytes, ctype="text/html; charset=utf-8"):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p = urlparse(self.path)
        path, q = p.path, parse_qs(p.query)
        port = self.server.server_address[1]
        if path == "/manhwa/demo":
            return self._send((DETAIL % {"port": port}).encode())
        if path == "/manhwa/demo/chapter-12":
            return self._send((READER_B64 % {"port": port}).encode())
        if path == "/manhwa/demo/chapter-13":
            return self._send((READER_BARE % {"port": port}).encode())
        if path.startswith("/manhwa/demo/"):
            return self._send((READER % {"port": port}).encode())
        if path == "/search":
            if q.get("q") == ["demo"]:
                return self._send(SEARCH_JSON.encode(), "application/json")
            return self._send(b'{"status":0,"data":[]}', "application/json")
        if path in IMAGE_PATHS:
            # 故意统一返回 PNG（不看后缀）：验证程序是按文件头而不是后缀判断格式
            return self._send(page_png(path), "image/png")
        self.send_response(404)
        self.end_headers()

    def do_HEAD(self):
        if urlparse(self.path).path in IMAGE_PATHS:
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(PNG)))
            self.end_headers()
            return
        self.send_response(404)
        self.end_headers()


class _ReuseServer(socketserver.ThreadingTCPServer):
    """允许端口重用的假服务器。

    两个假服务（假站点 8731 / 假接口 8733）会在同一轮里被多层各起一次。
    默认 allow_reuse_address 是 False，上一层哪怕是「刚关掉」的，下一层也可能
    bind 不上 —— Windows 上直接 WinError 10048 把整层判红，POSIX 上是 TIME_WAIT
    期间的偶发失败。放在**类属性**上才是生效的（构造时会读它再 bind），
    构造完再赋实例属性已经晚了一步。
    """

    allow_reuse_address = True
    daemon_threads = True


def _stop_server(srv) -> None:
    """关掉假服务器，并**真正把端口还回去**。

    ⚠ 只调用 shutdown() 是不够的：shutdown 只让 serve_forever 退出，监听套接字
    还占着端口。什么时候释放要看那个 Thread 对象什么时候被 GC 掉 —— 于是就成了
    「跑十遍错一遍」的偶发失败，最难查。必须补一个 server_close()。
    """
    for fn in (srv.shutdown, srv.server_close):
        try:
            fn()
        except Exception:  # noqa: BLE001
            pass


def start_site():
    srv = _ReuseServer(("127.0.0.1", PORT), FakeSite)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    core.BASE = f"http://127.0.0.1:{PORT}"
    return srv


def test_parser():
    print("\n=== parser selftest ===")
    return core._selftest() == 0


def test_cli(url: str, out: Path):
    print("\n=== CLI 全流程 ===")
    rcs = [
        core.main(["--quiet", "search", "demo"]),
        core.main(["--quiet", "chapters", url]),
        core.main(["--quiet", "download", url, "--chapters", "11,148.5", "--cbz",
                   "-o", str(out), "--delay", "0", "--dry-run"]),
        core.main(["--quiet", "download", url, "--chapters", "11,148.5", "--cbz",
                   "-o", str(out), "--delay", "0", "--no-images"]),
        core.main(["--quiet", "download", url, "--chapters", "11", "--cbz",
                   "-o", str(out), "--delay", "0"]),   # 第二次：应全部跳过（续传）
        core.main(["--quiet", "download", url, "--chapters", "12,13", "--cbz",
                   "-o", str(out), "--delay", "0"]),   # 12=Base64 形态，13=只能靠 CDN 探测
    ]
    files = sorted(str(p.relative_to(out)).replace("\\", "/") for p in out.rglob("*"))
    need = ["Demo Manga/Chapter 11.cbz", "Demo Manga/Chapter 148.5.cbz",
            "Demo Manga/Chapter 11/001.png", "Demo Manga/Chapter 11/004.png",
            "Demo Manga/Chapter 12.cbz", "Demo Manga/Chapter 13.cbz"]
    ok = all(n in files for n in need) and all(r == 0 for r in rcs)

    # 关键：页面上有 40 张相关漫画缩略图，正文只有 4 页 —— 一张杂项都不该被下载
    pages = sorted(p for p in files if p.startswith("Demo Manga/Chapter 11/"))
    ok = ok and len(pages) == 4
    print("   Chapter 11 实际下载：", pages)

    # Chapter 12：真实形态（Base64 清单 + 379 张干扰缩略图），必须是 12 页
    pages12 = sorted(p for p in files if p.startswith("Demo Manga/Chapter 12/"))
    ok = ok and len(pages12) == 12
    print("   Chapter 12 实际下载：", len(pages12), "页 ->", pages12[:2], "…", pages12[-1:])

    # Chapter 13：页面不给任何地址，只能靠 HEAD 探测 CDN 目录规律，必须是 7 页
    pages13 = sorted(p for p in files if p.startswith("Demo Manga/Chapter 13/"))
    ok = ok and len(pages13) == 7
    print("   Chapter 13 实际下载：", len(pages13), "页 ->", pages13[:2], "…", pages13[-1:])

    cbz = out / "Demo Manga" / "Chapter 11.cbz"
    if cbz.is_file():
        with zipfile.ZipFile(cbz) as z:
            names = z.namelist()
            info = z.read("ComicInfo.xml").decode("utf-8")
        print("   CBZ:", names)
        ok = ok and names[:4] == ["001.png", "002.png", "003.png", "004.png"] \
            and "<Number>11</Number>" in info
    print("   CLI 结果:", "通过" if ok else "失败", rcs)
    return ok


def test_gui(url: str, out: Path):
    print("\n=== GUI 冒烟 ===")
    import tkinter as tk
    import manga18_gui as gui

    for n in ("showinfo", "showwarning", "showerror", "askokcancel"):
        setattr(gui.messagebox, n, lambda *a, **k: None)

    # ⚠ 必须在**建窗口之前**设 DPI 感知，和 `manga18_gui.main()` 走同一条路。
    # 本程序是 DPI 感知的，而感知与否会让 **Tk 的字体度量**整体变化（125% 下
    # 同一份代码的需求高差 ~90px）—— 测试里不设，量到的就不是用户看到的那个界面，
    # 布局判据会把真问题判成绿（踩过：先用不感知的模式量出"全绿"，切回感知模式才发现
    # 内容根本装不下）。
    gui.enable_dpi_awareness()

    root = tk.Tk()
    root.withdraw()
    app = gui.App(root)
    root.update()

    def wait_idle(timeout=60):
        t0 = time.time()
        while app.busy and time.time() - t0 < timeout:
            root.update()
            time.sleep(0.05)
        root.update()

    app.var_keyword.set("demo")
    app.on_search()
    wait_idle()
    rows = app.tv_manga.get_children()

    app.var_url.set(url)
    app.on_load()
    wait_idle()
    n_ch = len(app.tv_ch.get_children())
    auto = len(app.selected)

    app._set_all(False)
    app._set_ch_checked(11.0, True)
    app._set_ch_checked(148.5, True)
    picked = sorted(app.selected)

    app.var_out.set(str(out))
    app.var_cbz.set(True)
    app.var_keep.set(True)
    app.on_download()
    wait_idle()

    files = sorted(str(p.relative_to(out)).replace("\\", "/") for p in out.rglob("*"))
    ok = (len(rows) == 2 and n_ch == 6 and auto == 5 and picked == [11.0, 148.5]
          and "Demo Manga/Chapter 11.cbz" in files
          and "Demo Manga/Chapter 148.5/004.png" in files)
    print(f"   搜索行数={len(rows)} 章节数={n_ch} 默认勾选={auto} 手动勾选={picked}")

    # ---- 翻译：同样的勾选，走界面上的「翻译勾选章节」（接口用本地假服务）----
    import manga18_translate as tr
    srv = start_fake_api()
    try:
        FakeOpenAI.reset()
        mode = "all" if HAVE_PIL else "text"
        app.var_api_base.set(f"http://127.0.0.1:{TRANS_PORT}/v1")
        app.var_api_key.set("gui-key")
        app.var_model.set("fake-vl")
        app.var_tr_mode.set(mode)
        app.var_tr_cbz.set(bool(HAVE_PIL))
        app.on_translate()
        wait_idle(timeout=120)

        tr_files = sorted(str(p.relative_to(out)).replace("\\", "/")
                          for p in out.rglob("*"))
        txt = out / "Demo Manga" / "Chapter 11" / tr.TEXT_NAME
        script_ok = txt.is_file() and "你好呀。" in txt.read_text(encoding="utf-8")
        overlay_ok = True
        if HAVE_PIL:
            zh = out / "Demo Manga" / "Chapter 11" / tr.OUT_DIR_NAME
            overlay_ok = (zh / "001.png").is_file() and (zh / "004.png").is_file()
        print(f"   界面翻译 {mode}：接口调用 {len(FakeOpenAI.calls)} 次，"
              f"译文脚本={'有' if script_ok else '无'}"
              + (f"，嵌字图={'有' if overlay_ok else '无'}" if HAVE_PIL else ""))
        # 下载过 2 章、各 4 页 → 8 次调用；每页内容必须都进过接口
        ok &= script_ok and overlay_ok and len(FakeOpenAI.calls) == 8
        ok &= all(im.startswith("data:image/") for im in FakeOpenAI.images)
    finally:
        _stop_server(srv)

    app.on_stop()

    # ---- 引擎切换的控件联动 ----
    # 三个引擎分三组控件，靠 _on_engine 灰掉用不上的那几组。控件名改错、
    # Frame 拆错，界面上不会报错、只是「填了没反应」，所以在这里顶一道。
    def disabled(frame) -> bool:
        # 得递归走：_set_kids 是递归下发的，而中间的 ttk.Frame 本身没有 state
        # 选项（cget("state") 会抛 TclError），直接看下一层会一个都收不到。
        states: list = []

        def walk(w):
            for c in w.winfo_children():
                try:
                    states.append(str(c.cget("state")))
                except tk.TclError:
                    pass
                walk(c)

        walk(frame)
        return bool(states) and all(s == "disabled" for s in states)

    eng_ok = True
    orig_eng = app.var_tr_engine.get()
    # 五个引擎各有一组（或几组）参数控件，靠 _on_engine 收起 / 显示。
    # 注意 paddle 与 ppocr **不再是同一组**：它们确实是同一个在线服务、同一个令牌，
    # 但 ppocr 那排自己带令牌框（两个 Entry 绑同一个 StringVar），
    # 因为让 ppocr 借用 paddle 那排就得连带显示「PaddleOCR-VL 的模型名」——
    # 对 ppocr 没用，白占一行高度，还容易让人以为要填。
    # umi 是完全独立的本机引擎，地址填在自己的 frm_umi 里。
    for eng, want_on, want_off in (
            ("vision", (app.frm_vision,), (app.frm_ocr_lang, app.frm_paddle,
                                           app.frm_shared, app.frm_ppocr,
                                           app.frm_umi)),
            ("ocr", (app.frm_ocr_lang, app.frm_shared),
             (app.frm_vision, app.frm_paddle, app.frm_ppocr, app.frm_umi)),
            ("paddle", (app.frm_paddle, app.frm_shared),
             (app.frm_vision, app.frm_ocr_lang, app.frm_ppocr, app.frm_umi)),
            ("ppocr", (app.frm_ppocr, app.frm_shared),
             (app.frm_vision, app.frm_ocr_lang, app.frm_paddle, app.frm_umi)),
            ("umi", (app.frm_umi, app.frm_shared),
             (app.frm_vision, app.frm_ocr_lang, app.frm_paddle, app.frm_ppocr))):
        app.var_tr_engine.set(eng)
        app._on_engine()
        root.update()
        bad = [f.__name__ for f in want_on if disabled(f)]
        bad += [f.__name__ for f in want_off if not disabled(f)]
        if bad:
            eng_ok = False
            print(f"   引擎 {eng} 控件联动不对：{bad}")
    # 循环把引擎停在了「paddle」，而 _on_close 会把当前引擎写进配置文件。
    # 配置在这一层是跟翻译测试共用的临时文件，不还原的话下一层读到的引擎
    # 就成了 paddle。这里只是检查控件联动，没有理由改变用户的引擎选择。
    app.var_tr_engine.set(orig_eng)
    app._on_engine()
    root.update()
    print("   引擎切换控件联动:", "通过" if eng_ok else "失败")
    ok &= eng_ok

    # ---- 布局体检：控件「存在、可用、配置正确」都不代表它**看得见** ----
    # tkinter 的 pack / grid 不换行，超出窗口的控件会被静静裁掉（不报错、没滚动条）。
    # 踩过两次，都是用户先发现的：
    #   · 五个识别引擎平铺一行，第 5 个「Umi-OCR」整个落到窗口外 ——
    #     功能断言全绿，用户的结论却是「识别引擎里没加上 umi」；
    #   · 「翻译」框的提示标签按自己的宽度折行（和 fill="x" 成环），要 896px 宽，
    #     连窗口最小宽 900 都顶不住；提示又写得长，整窗需求高顶到 790px，
    #     超出默认 700 —— 空间不够时 pack 从最后 pack 的挤，列表区被压到见底。
    # 判据复用 debug/check_gui_layout.py（同一个东西给人和给套件用，避免两处判据走偏）:
    # 宽度是硬失败；高度只允许「带滚动条的列表区」被压，且压完还得留得住几行。
    # ⚠ 必须 deiconify 把窗口真正 map 出来再量：没 map 的时候 winfo_width() 返回 1、
    #   控件收不到 <Configure>，那些自动折行的标签量出来全是假的（会把问题藏起来）。
    sys.path.insert(0, str(ROOT / "debug"))
    import check_gui_layout as layout   # noqa: E402
    # DPI 感知已在 test_gui 开头设好（和 main() 同一条路），所以这里量到的就是
    # 用户实际看到的那个界面；窗口尺寸从 App 自己的 geometry/minsize 读，也不另抄。
    mw, mh = root.minsize()
    dw, dh = layout._geom(root)
    root.deiconify()
    root.update()
    lay_bad = 0
    for eng in layout.ENGINES:
        app.var_tr_engine.set(eng)
        app._on_engine()
        root.update()
        before = lay_bad
        lay_bad += layout.check_one(root, app, mw, mh, f"{eng} 最小尺寸",
                                    floor=40, hard=False)
        lay_bad += layout.check_one(root, app, dw, dh, f"{eng} 默认尺寸",
                                    floor=layout.MIN_LISTS, hard=True)
        print(f"   引擎 {eng} 布局:", "通过" if lay_bad == before else "失败")
    root.withdraw()
    app.var_tr_engine.set(orig_eng)
    app._on_engine()
    root.update()
    print("   布局体检:", "通过" if lay_bad == 0 else f"失败（{lay_bad} 处）")
    ok &= (lay_bad == 0)

    app._on_close()
    print("   GUI 结果:", "通过" if ok else "失败")
    return ok


# --------------------------------------------------------------------------
# 翻译链路测试（假 OpenAI 接口，离线、不花钱）
# --------------------------------------------------------------------------

TRANS_PORT = 8733

FAKE_BLOCKS = [
    {"box": [60, 60, 940, 260], "text": "Hello there!", "zh": "你好呀。"},
    {"box": [80, 560, 920, 660], "text": "The next morning.", "zh": "第二天早上。",
     "kind": "narration"},
]

HAVE_PIL = False
try:
    import PIL  # noqa: F401
    HAVE_PIL = True
except ImportError:
    pass


class FakeOpenAI(http.server.BaseHTTPRequestHandler):
    """假扮 OpenAI 兼容接口，用来离线跑通整条翻译链路。"""

    calls: list = []
    images: list = []
    systems: list = []
    lang = "en"
    blocks: list = []
    fail_next = 0

    def log_message(self, *a):  # noqa: A003
        pass

    @classmethod
    def reset(cls, lang="en", blocks=None, fail_next=0) -> None:
        cls.calls = []
        cls.images = []
        cls.systems = []
        cls.lang = lang
        cls.blocks = FAKE_BLOCKS if blocks is None else blocks
        cls.fail_next = fail_next

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n)
        type(self).calls.append(self.path)

        if type(self).fail_next > 0:
            type(self).fail_next -= 1
            self.send_response(429)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        body = json.loads(raw.decode("utf-8"))
        type(self).systems.append(body["messages"][0]["content"])
        img = ""
        for part in body["messages"][-1]["content"]:
            if part.get("type") == "image_url":
                img = part["image_url"]["url"]
        type(self).images.append(img)

        content = json.dumps({"lang": type(self).lang, "blocks": type(self).blocks},
                             ensure_ascii=False)
        data = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def start_fake_api():
    srv = _ReuseServer(("127.0.0.1", TRANS_PORT), FakeOpenAI)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def solid_png(w: int, h: int, rgb=(252, 251, 249)) -> bytes:
    """用标准库手搓一张纯色 PNG（测试夹具，避免测试依赖 Pillow）。"""
    import struct
    import zlib
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw))
            + chunk(b"IEND", b""))


def make_page(path: Path, w: int = 1000, h: int = 900, variant: int = 0) -> None:
    """造一页漫画。有 Pillow 就画成「白气泡 + 黑框 + 原文」，能真正验证抹字链路。

    variant 让每页内容不同 —— 翻译结果按「图片内容哈希」缓存，内容一样的页会直接复用，
    测试里如果每页都长得一样，接口调用次数就对不上了。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    if not HAVE_PIL:
        path.write_bytes(solid_png(w, h, (252 - variant * 8, 251, 249)))
        return
    from PIL import Image, ImageDraw
    im = Image.new("RGB", (w, h), (252, 251, 249))
    d = ImageDraw.Draw(im)
    d.rectangle((10, 10, w - 10, h - 10), outline=(20, 20, 20), width=4)
    d.ellipse((30, 30, w - 30, 300), fill=(255, 255, 255), outline=(20, 20, 20), width=3)
    d.text((110, 150), f"Hello there! (page {variant})", fill=(10, 10, 10))
    d.rectangle((60, 540, w - 60, 680), fill=(18, 18, 18))
    d.text((110, 600), "The next morning.", fill=(240, 240, 240))
    im.save(path)


def test_translate(work: Path) -> bool:
    print("\n=== 翻译链路（假接口，离线）===")
    import manga18_translate as tr

    srv = start_fake_api()
    ok = True
    base = f"http://127.0.0.1:{TRANS_PORT}/v1"
    ac = tr.ApiConfig(base=base, key="test-key", model="fake-vl",
                      json_mode=False, timeout=20, retries=3,
                      slice_max=1600, slice_overlap=80)
    try:
        chapter = work / "Demo Manga" / "Chapter 11"
        if work.exists():
            shutil.rmtree(work)
        for i in (1, 2, 3):
            make_page(chapter / f"{i:03d}.png", variant=i)

        client = tr.VisionClient(ac, log=lambda m: None)
        # 没有 Pillow 就只能测纯文本/JSON 输出（嵌字必须要 Pillow）
        full_mode = "all" if HAVE_PIL else "text"
        options = tr.TranslateOptions(mode=full_mode, render=tr.RenderOptions(),
                                      jobs=1, pack_cbz=True)
        fonts = tr.FontBook(tr.find_cjk_font()) if HAVE_PIL else None

        # ---------- 1) 首次翻译 ----------
        FakeOpenAI.reset()
        t = tr.Translator(client, ac, log=lambda m: None)
        rep = t.translate_folder(chapter, options, fonts=fonts)
        print(f"   首次（--mode {full_mode}）：{rep.ok_pages} 页 / {rep.blocks} 条译文 / "
              f"接口调用 {len(FakeOpenAI.calls)} 次")
        ok &= rep.ok_pages == 3 and rep.blocks == 6
        ok &= len(FakeOpenAI.calls) == 3
        # 请求里必须带 data URL 图片
        ok &= all(im.startswith("data:image/") for im in FakeOpenAI.images)
        # 提示词里要有 JSON 结构约定
        ok &= all("blocks" in s and "zh" in s for s in FakeOpenAI.systems)
        # data URL 解出来必须是真图
        raw = base64.b64decode(FakeOpenAI.images[0].split(",", 1)[1])
        ok &= (tr.image_size_from_bytes(raw) or (0, 0))[0] > 0
        print(f"   请求携带图片：{FakeOpenAI.images[0][:38]}…  解出尺寸 {tr.image_size_from_bytes(raw)}")

        # ---------- 2) 产物 ----------
        txt = chapter / tr.TEXT_NAME
        js = chapter / tr.JSON_NAME
        cache = chapter / tr.CACHE_NAME
        print(f"   产物：{sorted(p.name for p in chapter.iterdir() if not p.name.startswith('0'))}")
        ok &= txt.is_file() and "你好呀。" in txt.read_text(encoding="utf-8")
        ok &= cache.is_file()
        if HAVE_PIL:
            ok &= js.is_file() and len(json.loads(js.read_text(encoding="utf-8"))["pages"]) == 3
            zh = sorted(p.name for p in (chapter / tr.OUT_DIR_NAME).iterdir())
            cbz = chapter.parent / "Chapter 11 [中文].cbz"
            print(f"   嵌字产物：{zh}   CBZ：{cbz.name if cbz.is_file() else '（无）'}")
            ok &= zh == ["001.png", "002.png", "003.png"] and cbz.is_file()
        else:
            print("   （未装 Pillow，跳过 JSON 产物、嵌字与 CBZ 断言）")

        # ---------- 3) 第二次：应全部命中缓存，不再调接口 ----------
        FakeOpenAI.reset()
        t2 = tr.Translator(client, ac, log=lambda m: None)
        rep2 = t2.translate_folder(chapter, options, fonts=fonts)
        n_cached = sum(1 for p in rep2.pages if p.from_cache)
        print(f"   二次：命中缓存 {n_cached}/3 页，接口调用 {len(FakeOpenAI.calls)} 次")
        ok &= n_cached == 3 and len(FakeOpenAI.calls) == 0

        # ---------- 4) --recheck：忽略缓存重新翻 ----------
        FakeOpenAI.reset()
        t3 = tr.Translator(client, ac, log=lambda m: None)
        t3.translate_folder(chapter, tr.TranslateOptions(
            mode="text", render=tr.RenderOptions(), jobs=1, overwrite=True), fonts=None)
        print(f"   --recheck：接口调用 {len(FakeOpenAI.calls)} 次")
        ok &= len(FakeOpenAI.calls) == 3

        # ---------- 5) 429 限流自动重试 ----------
        FakeOpenAI.reset(fail_next=1)
        four = tr.Translator(client, ac, log=lambda m: None).translate_folder(
            chapter, tr.TranslateOptions(mode="text", render=tr.RenderOptions(),
                                         jobs=1, overwrite=True, pages="1"), fonts=None)
        print(f"   限流重试：接口调用 {len(FakeOpenAI.calls)} 次（含 1 次 429），成功 {four.ok_pages} 页")
        ok &= len(FakeOpenAI.calls) == 2 and four.ok_pages == 1 and not four.failed

        # ---------- 6) --pages 只翻指定页 ----------
        FakeOpenAI.reset()
        tr.Translator(client, ac, log=lambda m: None).translate_folder(
            chapter, tr.TranslateOptions(mode="text", render=tr.RenderOptions(),
                                         jobs=1, overwrite=True, pages="2-3"), fonts=None)
        print(f"   --pages 2-3：接口调用 {len(FakeOpenAI.calls)} 次")
        ok &= len(FakeOpenAI.calls) == 2

        # ---------- 7) 拟声词开关 ----------
        sfx = FAKE_BLOCKS + [{"box": [10, 700, 400, 880], "text": "BANG!", "zh": "砰！",
                              "kind": "sfx"}]
        FakeOpenAI.reset(blocks=sfx)
        keep = tr.Translator(client, ac, log=lambda m: None).translate_folder(
            chapter, tr.TranslateOptions(mode="json", render=tr.RenderOptions(),
                                         jobs=1, overwrite=True, pages="1"), fonts=None)
        FakeOpenAI.reset(blocks=sfx)
        drop = tr.Translator(client, ac, log=lambda m: None).translate_folder(
            chapter, tr.TranslateOptions(mode="json",
                                         render=tr.RenderOptions(translate_sfx=False),
                                         jobs=1, overwrite=True, pages="1"), fonts=None)
        print(f"   拟声词：保留 {keep.blocks} 条 / --no-sfx {drop.blocks} 条")
        ok &= keep.blocks == 3 and drop.blocks == 2

        # ---------- 8) 本来就是中文的页面：不产出嵌字图 ----------
        FakeOpenAI.reset(lang="zh", blocks=[])
        zh_only = work / "Demo Manga" / "Chapter 12"
        make_page(zh_only / "001.png", 800, 600, variant=9)
        zrep = tr.Translator(client, ac, log=lambda m: None).translate_folder(
            zh_only, tr.TranslateOptions(mode=full_mode, render=tr.RenderOptions(), jobs=1),
            fonts=fonts)
        body = (zh_only / tr.TEXT_NAME).read_text(encoding="utf-8")
        marked = "无文字" in body
        print(f"   纯中文页：{zrep.blocks} 条译文，脚本标注「无文字」：{marked}")
        ok &= zrep.blocks == 0 and marked
        if HAVE_PIL:
            # 本来就是中文的页要原样留一份到 _zh/，读者翻到这页才不会断档
            from PIL import Image
            copy = zh_only / tr.OUT_DIR_NAME / "001.png"
            same = (copy.is_file()
                    and Image.open(copy).convert("RGB").tobytes()
                    == Image.open(zh_only / "001.png").convert("RGB").tobytes())
            print(f"   纯中文页在 _zh/ 里保留原图（不作改动，保证阅读连贯）：{same}")
            ok &= same

        # ---------- 9) 内容相同的页只翻一次（按图片哈希去重，省钱）----------
        FakeOpenAI.reset()
        dup = work / "Demo Manga" / "Chapter 14"
        for i in (1, 2, 3):
            make_page(dup / f"{i:03d}.png", variant=5)     # 三页内容完全一样
        drep = tr.Translator(client, ac, log=lambda m: None).translate_folder(
            dup, tr.TranslateOptions(mode="json", render=tr.RenderOptions(), jobs=1),
            fonts=None)
        cached_n = sum(1 for p in drep.pages if p.from_cache)
        print(f"   内容相同的 3 页：接口调用 {len(FakeOpenAI.calls)} 次，"
              f"复用缓存 {cached_n} 页，仍产出 {drep.blocks} 条译文")
        ok &= len(FakeOpenAI.calls) == 1 and cached_n == 2 and drep.blocks == 6

        # ---------- 10) 长条漫自动切片 ----------
        FakeOpenAI.reset()
        strip = work / "Demo Manga" / "Chapter 13"
        make_page(strip / "001.png", 800, 6000) if HAVE_PIL else None
        if not HAVE_PIL:
            strip.mkdir(parents=True, exist_ok=True)
            (strip / "001.png").write_bytes(solid_png(800, 6000))
        srep = tr.Translator(client, ac, log=lambda m: None).translate_folder(
            strip, tr.TranslateOptions(mode="json", render=tr.RenderOptions(), jobs=1),
            fonts=None)
        n_slices = srep.pages[0].slices
        print(f"   高 6000px 长条：切成 {n_slices} 段，接口调用 {len(FakeOpenAI.calls)} 次"
              + ("" if HAVE_PIL else "（无 Pillow 无法裁图，降级为整张送）"))
        ok &= len(FakeOpenAI.calls) == n_slices
        if HAVE_PIL:
            ok &= n_slices > 1
        else:
            ok &= n_slices == 1

        # ---------- 11) 命令行整条链路 ----------
        def _cli(argv):
            """argparse 遇到不认识的参数会抛 SystemExit，捕获掉，
            否则一个参数写错就会把整个测试进程带走、连汇总都打不出来。"""
            try:
                return int(core.main(argv)), ""
            except SystemExit as e:
                return (e.code if isinstance(e.code, int) else 1), f"SystemExit({e.code})"

        # 这里必须显式钉 `--engine vision`：不写的话引擎来自配置文件，而配置
        # 文件在这一层是跟 GUI 测试共用的临时文件 —— GUI 关窗会把自己的引擎
        # 选择写回去。GUI 测试恰好把引擎切到过 paddle，于是这条用例会莫名其妙
        # 走进 paddle 分支、报「没有 token」。用例测的是 vision 这条路径，
        # 就该把引擎写死，别让它依赖前一层留下的状态。
        FakeOpenAI.reset()
        rc, note = _cli(["--quiet", "translate", str(chapter), "--engine", "vision",
                         "--mode", "text",
                         "--api-base", f"http://127.0.0.1:{TRANS_PORT}/v1",
                         "--api-key", "k", "--model", "fake-vl", "--recheck",
                         "--workers", "1"])
        print(f"   命令行 translate 退出码 {rc}{note}，接口调用 {len(FakeOpenAI.calls)} 次")
        ok &= rc == 0 and len(FakeOpenAI.calls) == 3

        # ---------- 12) 接口不通时给出非 0 退出码，而不是静默成功 ----------
        FakeOpenAI.reset()
        rc2, note2 = _cli(["--quiet", "translate", str(chapter), "--engine", "vision",
                           "--mode", "text",
                           "--api-base", "http://127.0.0.1:1/v1", "--api-key", "",
                           "--model", "m", "--api-timeout", "1"])
        print(f"   接口不通时退出码 {rc2}{note2}（应为非 0）")
        ok &= rc2 != 0 and not note2
    finally:
        _stop_server(srv)

    print("   翻译结果:", "通过" if ok else "失败")
    return bool(ok)


def run_selftest(script: Path, title: str, fallback_note: str = "") -> bool:
    """用子进程跑某个模块的 `--selftest`。

    子进程有两个好处：模块的导入副作用（PIL / onnxruntime 缺失时的降级路径）
    不会污染本进程；而且顺带验证 `--selftest` 这个入口本身没被改坏。

    **这些自检必须完全不联网、不加载模型**：OCR 那块只测切片/去重/语种判定/聚合，
    免费翻译那块的接口用假传输替身。真图 + 真模型 + 真接口的验证不放在这里。
    """
    print(f"\n=== {title} ===")
    if not script.exists():
        print(f"   找不到 {script}")
        return False
    try:
        r = subprocess.run([sys.executable, str(script), "--selftest"],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", cwd=str(ROOT), timeout=180)
    except Exception as e:  # noqa: BLE001
        print("   跑自检时异常:", e)
        return False

    lines = [ln for ln in (r.stdout or "").splitlines() if ln.strip()]
    for ln in lines[-3:]:
        print("   ", ln.strip())
    if fallback_note and lines:
        print("   ", fallback_note)
    if r.returncode != 0:
        print("   --- 完整输出 ---")
        print(r.stdout)
        print(r.stderr)
        return False
    return True


def test_ocr_probe() -> bool:
    """OCR 探针的离线自检。

    探针本身要跑真图 + 真模型，没法进离线套件；但它「切片 / 去重 / 语种判定」
    这几块是纯逻辑，算错了会静默给出错误结论（比如把并排的两行台词合并成一句，
    或者切片漏一段导致漏字），所以单独抽出来在这里守。

    用子进程跑，顺带验证 `--selftest` 这个入口本身没被改坏。
    """
    print("\n=== OCR 探针自检（离线，不加载模型）===")
    probe = ROOT / "tests" / "ocr_probe.py"
    if not probe.exists():
        print("   找不到 tests/ocr_probe.py")
        return False

    try:
        r = subprocess.run([sys.executable, str(probe), "--selftest"],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", cwd=str(ROOT), timeout=120)
    except Exception as e:  # noqa: BLE001
        print("   跑自检时异常:", e)
        return False

    lines = [ln for ln in (r.stdout or "").splitlines() if ln.strip()]
    for ln in lines[-3:]:
        print("   ", ln.strip())
    if r.returncode != 0:
        print("   --- 完整输出 ---")
        print(r.stdout)
        print(r.stderr)
        return False
    return True


def test_ocr_module() -> bool:
    """正式 OCR 模块（manga18_ocr.py）的纯逻辑自检。

    跟上面的探针不是一回事：探针是当初验证可行性用的脚本，这个是真正集成进
    下载链路的那份代码。它里面全是「算错了也不报错、只是安静地给出错误结论」的
    逻辑 —— 水印误判会删掉真台词、气泡聚合错了会把并排两句话并成一句、
    重叠度量用错（IoU 而不是「交叠/较小框」）会漏掉嵌套的重复框。端到端跑图
    根本查不出这些，只能靠这一层顶住。
    """
    return run_selftest(ROOT / "manga18_ocr.py", "OCR 模块自检（离线，不加载模型）")


def test_freetrans_module() -> bool:
    """免费翻译链路（manga18_freetrans.py）的离线自检。

    接口全用假传输替身，一个网络请求都不发。守的是这条链路里最容易静默出错的几点：
      · 接口把原文原样吐回来（连大小写都不改，或只改大小写）必须被当成失败 ——
        否则图上会多出一块「译文」其实还是英文；
      · 缓存命中的值也必须过同一道校验 —— 缓存是留在磁盘上跨版本存在的，
        改了代码旧坏值还在，实测就被这个坑过一次；
      · 一家接口挂了要能落到下一家，部分成功要保留已翻好的部分。
    """
    return run_selftest(ROOT / "manga18_freetrans.py", "免费翻译自检（离线，假接口）")


def test_paddleocr_module() -> bool:
    """PaddleOCR-VL 在线识别（manga18_paddleocr.py）的离线自检。

    提交/轮询/取回三段全用假接口替身，一个网络请求都不发。这一层守的是
    「不报错但结果不可用」的那类问题：
      · **收了 image 区域** —— 它的框是整块画面（实测一块 720×2018），拿去抹字
        会把整格人物特写糊掉。这是本引擎最需要在代码层挡住的一条；
      · 水印区域漏进成块环节 —— 站点水印被判成 `text` 是常态，漏了就会在图上
        多糊一块字；
      · 任务失败/卡住被当成「这页没文字」静默吞掉 —— 那会把整页漏翻而日志看不出来；
      · token 没配时报 401 而不是给人话。
    """
    return run_selftest(ROOT / "manga18_paddleocr.py",
                        "PaddleOCR-VL 自检（离线，假接口）")


def test_ppocr_module() -> bool:
    """PP-OCRv6 在线识别（manga18_ppocr.py）的离线自检。

    和 paddle 同一个在线服务，但任务类型是 ocr（行级框）而不是 doc_parsing
    （版面区域框），返回结构完全不同。这一层守的是最容易静默出错的几处：
      · **把 ocrResults 当成 layoutParsingResults** —— 会一个行框都解析不出来，
        表现为整页空白但日志无异常；
      · **尺寸从 prunedResult 取**（其实在 dataInfo）—— 会把所有坐标算歪；
      · **行框不聚合** —— 一个气泡 6 行变成 6 块碎片译文互相打架；
      · **下载结果时带了 bearer** —— 预签名 URL 会被对象存储判成 400；
      · token 没配时报 401 而不是给人话。
    """
    return run_selftest(ROOT / "manga18_ppocr.py",
                        "PP-OCRv6 自检（离线，假接口）")


def test_umi_module() -> bool:
    """Umi-OCR 本机识别（manga18_umi.py）的离线自检。

    Umi-OCR 是要用户自己启动的本地程序，本机不一定装了，所以这里全用假传输替身，
    一个请求都不发。这一层守的是几处「不说错话但结果全错」的地方：
      · **把 box 当成 [x0,y0,x1,y1]** —— 它给的是 4 个角点（左上/右上/右下/左下），
        直接按矩形解会把宽高和坐标全算歪；
      · **code==101 被当成失败** —— 101 是「图里没字」，是正常结果，当成异常会让
        整页留白还报错；
      · **失败时把 data 当列表解** —— 失败时 data 是错误原因字符串，解出来会得到
        一堆莫名其妙的字符当译文；
      · **data.format 没钉住** —— 不显式要 dict 就吐回一整个字符串、没有坐标，
        等于白识别；而且用户 options 是后合并的，钉顺序错了会被覆盖；
      · **行框不聚合** —— 一个气泡被拆成好几行，译文互相打架。
    """
    return run_selftest(ROOT / "manga18_umi.py",
                        "Umi-OCR 自检（离线，假接口）")


def test_nhentai_errors() -> bool:
    """nhentai 的离线回归（假传输替身，一个请求都不发）。

    分两块：
    **下载侧** —— 守的是几处「看着下完了、其实缺页」的静默错误：
      · **失败只在日志里飘一下** —— 关掉窗口就没了，retry 无从下手，必须落盘；
      · **断点续传只看「文件非空」** —— 下了一半的文件也是非空的，会被一直跳过，
        直到打包 CBZ 才发现少页，所以要查魔数和文件尾结束标记；
      · **用了哪台 CDN 没记** —— 重试还在同一台挂着的服务器上撞墙，得轮换；
      · **整本加载失败不算失败** —— 那才是最该重试的一种；
      · **记录文件写坏了带崩下载器** —— 读不出来就重建，不能让整本下不了。
    **搜索侧** —— 翻回看过的页必须走缓存（不然翻页就是在打站点），总页数读不到时
    只能当「还有/没有了」用、不能当精确值显示给用户，搜索历史写坏了也不能带崩界面。
    """
    print("\n=== nhentai 离线（失败记录 / 重新下载 / 搜索）===")
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "test_nhentai_errors", ROOT / "tests" / "test_nhentai_errors.py")
    if spec is None or spec.loader is None:
        print("   找不到 tests/test_nhentai_errors.py")
        return False
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # cleanup=False：本机有删除数量护栏，这层一次能删几十个文件，够触发。
    # 但跑完必须自己收走，否则每跑一次就在仓库根目录留一个 _t_nhentai_*。
    import shutil

    base = ROOT / f"_t_nhentai_{time.strftime('%H%M%S')}"
    try:
        return mod.run_all(base=base, cleanup=False) == 0
    except Exception as e:  # noqa: BLE001
        print("   异常:", e)
        import traceback
        traceback.print_exc()
        return False
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_unified_gui_layout() -> bool:
    """统一界面的控件**看得见**（不只是存在），两个标签页都量。

    新增控件最容易犯的错就是「加上了但被挤出窗口」—— tkinter 不会报错，
    也不给滚动条，静默裁掉。所以这里在默认尺寸和最小尺寸下各量一次真实坐标。
    ⚠ 两条踩过的坑，不照做就量的是假数据：
      ① 要设 DPI 感知，否则字体度量是另一套（量到的不是用户看到的那个界面）；
      ② Notebook 里**没选中的那页是未 map 的**，`winfo_width()` 全是 1，
         所以量之前必须先 `notebook.select(...)`；
      ③ `UnifiedApp.__init__` 自己会设 geometry，想压到最小尺寸得等它建完再改。

    manga18 那页是整块嵌进来的 `manga18_gui.App`，五个引擎单选项也在判据里 ——
    「识别引擎没加上 umi」就是这么冒出来的（它明明在、也能选中，只是被挤出窗口）。
    """
    print("\n=== 统一界面布局（两页控件可见性）===")
    try:
        import tkinter as tk
        import unified_gui as U
    except Exception as e:  # noqa: BLE001
        print("   跳过（tkinter 不可用）:", e)
        return True

    def visible(app, widget_names, root, W, H, tag):
        ok = True
        wx, wy = root.winfo_rootx(), root.winfo_rooty()
        for name in widget_names:
            owner = app.m18_tab.app if name.startswith("app.") else app.nh_tab
            w = getattr(owner, name[4:] if name.startswith("app.") else name, None)
            if w is None:
                print(f"   ✗ {tag}: 缺控件 {name}")
                ok = False
                continue
            x = w.winfo_rootx() - wx
            y = w.winfo_rooty() - wy
            bw, bh = w.winfo_width(), w.winfo_height()
            if not (bw > 1 and bh > 1 and x >= 0 and y >= 0
                    and x + bw <= W and y + bh <= H):
                print(f"   ✗ {tag}: {name} 被挤出窗口 "
                      f"(右下 {x + bw},{y + bh} vs 窗口 {W}x{H})")
                ok = False
        return ok

    M18 = ["app.tv_manga", "app.tv_ch", "app.frm_engine", "app.btn_run",
           "app.btn_translate", "app.btn_probe", "app.lbl_hint"]
    NH = ["cb_query", "cb_tags", "btn_search", "btn_prev", "btn_next",
          "e_jump", "btn_jump", "tv_results", "btn_download", "btn_retry",
          "btn_list_fail"]

    ok = True
    try:
        U.enable_dpi_awareness()
        sc = U._dpi_scale()
        for w, h, tag in ((1024, 800, "默认尺寸"), (900, 720, "最小尺寸")):
            root = tk.Tk()
            try:
                app = U.UnifiedApp(root)
                root.geometry(f"{round(w * sc)}x{round(h * sc)}")
                nb = app.notebook
                root.deiconify()
                root.update()
                root.update_idletasks()
                W, H = root.winfo_width(), root.winfo_height()

                nb.select(nb.tabs()[0])
                root.update()
                root.update_idletasks()
                # 五个引擎单选项是在循环里造的，只能顺着容器遍历
                for kid in app.m18_tab.app.frm_engine.winfo_children():
                    if kid.winfo_class() != "TRadiobutton":
                        continue
                    bw = kid.winfo_width()
                    x = kid.winfo_rootx() - root.winfo_rootx()
                    if bw <= 1 or x + bw > W:
                        print(f"   ✗ {tag}: 引擎单选项「{kid.cget('text')}」被挤出窗口")
                        ok = False
                if not visible(app, M18, root, W, H, tag + "/manga18"):
                    ok = False

                nb.select(nb.tabs()[1])
                root.update()
                root.update_idletasks()
                if not visible(app, NH, root, W, H, tag + "/nhentai"):
                    ok = False
                print(f"   {tag} {W}x{H}: {'全部可见' if ok else '有控件被裁'}")
            finally:
                root.destroy()
    except Exception as e:  # noqa: BLE001
        print("   异常:", e)
        import traceback
        traceback.print_exc()
        return False
    return ok


def main() -> int:
    srv = start_site()
    cli_out = ROOT / "_test_cli"
    gui_out = ROOT / "_test_gui"
    tr_out = ROOT / "_test_translate"
    for d in (cli_out, gui_out, tr_out):
        if d.exists():
            shutil.rmtree(d)
    url = f"{core.BASE}/manhwa/demo"

    # 把配置读写重定向到临时文件，避免测试覆盖用户真实的 manga18_config.json
    saved_cfg_path = core.default_config_path
    core.default_config_path = lambda: cli_out / "_test_config.json"

    results = {
        "解析器": test_parser(),
        "CLI": test_cli(url, cli_out),
    }
    try:
        results["GUI"] = test_gui(url, gui_out)
    except Exception as e:  # noqa: BLE001
        print("   GUI 测试异常:", e)
        results["GUI"] = False
    try:
        results["翻译"] = test_translate(tr_out)
    except Exception as e:  # noqa: BLE001
        import traceback
        print("   翻译测试异常:", e)
        traceback.print_exc()
        results["翻译"] = False
    finally:
        core.default_config_path = saved_cfg_path
        _stop_server(srv)

    try:
        results["OCR 探针"] = test_ocr_probe()
    except Exception as e:  # noqa: BLE001
        print("   OCR 探针测试异常:", e)
        results["OCR 探针"] = False

    try:
        results["OCR 模块"] = test_ocr_module()
    except Exception as e:  # noqa: BLE001
        print("   OCR 模块测试异常:", e)
        results["OCR 模块"] = False

    try:
        results["免费翻译"] = test_freetrans_module()
    except Exception as e:  # noqa: BLE001
        print("   免费翻译测试异常:", e)
        results["免费翻译"] = False

    try:
        results["PaddleOCR"] = test_paddleocr_module()
    except Exception as e:  # noqa: BLE001
        print("   PaddleOCR 测试异常:", e)
        results["PaddleOCR"] = False

    try:
        results["PP-OCRv6"] = test_ppocr_module()
    except Exception as e:  # noqa: BLE001
        print("   PP-OCRv6 测试异常:", e)
        results["PP-OCRv6"] = False

    try:
        results["Umi-OCR"] = test_umi_module()
    except Exception as e:  # noqa: BLE001
        print("   Umi-OCR 测试异常:", e)
        results["Umi-OCR"] = False

    try:
        results["nhentai离线"] = test_nhentai_errors()
    except Exception as e:  # noqa: BLE001
        print("   nhentai 离线测试异常:", e)
        results["nhentai重试"] = False

    try:
        results["统一界面布局"] = test_unified_gui_layout()
    except Exception as e:  # noqa: BLE001
        print("   统一界面布局测试异常:", e)
        results["统一界面布局"] = False

    print("\n" + "=" * 46)
    for k, v in results.items():
        print(f"  {'PASS' if v else 'FAIL'}  {k}")
    ok = all(results.values())
    print("=" * 46)
    print("总体：", "全部通过" if ok else "存在失败")
    if ok:  # 全部通过才清理产物
        for d in (cli_out, gui_out, tr_out):
            shutil.rmtree(d, ignore_errors=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
