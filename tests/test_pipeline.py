#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键汉化流水线的端到端测试（不需要联网、不需要真的 manga-ocr 服务）。

思路：把「站」和「服务」都换成假的 ——
* 站点：直接构造 MangaInfo + 预先放好图片，下载那一步自然被跳过（走的是
  `_has_images` 的续传判断，这本身就是真实路径）；
* 服务：起一个真的 HTTP 服务（ThreadingHTTPServer），实现 /health、/ocr、
  /ocr/hq，这样 multipart 编码、超时、JSON 解析这些**真代码**都会被跑到，
  而不是被 mock 掉。

跑法：python test_pipeline.py
"""

from __future__ import annotations

import base64
import io
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import manga18_dl as core            # noqa: E402
import manga18_translate as tr       # noqa: E402
import manga_ocr_bridge as bridge    # noqa: E402
import manga_pipeline as pipe        # noqa: E402

W, H = 400, 300


# --------------------------------------------------------------------------
# 假服务
# --------------------------------------------------------------------------

def _fake_jpeg() -> bytes:
    from PIL import Image
    im = Image.new("RGB", (W, H), (255, 255, 255))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=80)
    return buf.getvalue()


class _Handler(BaseHTTPRequestHandler):
    """最小可用的 manga-ocr 服务替身。"""

    protocol_version = "HTTP/1.1"
    omit_image = False          # 测试用：模拟「服务没给出成品图」

    def log_message(self, *a):  # 别把访问日志刷到测试输出里
        pass

    def _json(self, obj, code: int = 200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def do_GET(self):
        if self.path == "/health":
            return self._json({"status": "ok", "engine": "fake",
                               "rec_model": "fake", "translate": "fake"})
        if self.path.startswith("/ocr/hq/"):
            return self._json({"status": "done", "stage": "完成", "done": 1, "total": 1,
                               "result": self._result(render=False)})
        return self._json({"detail": "not found"}, 404)

    def do_POST(self):
        body = self._read_body()
        if not body.startswith(b"--"):
            return self._json({"detail": "不是 multipart"}, 400)
        if self.path.startswith("/ocr/hq"):
            return self._json({"success": True, "task_id": "t1"})
        if self.path.startswith("/ocr/hanify"):
            jpg = _fake_jpeg()
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(jpg)))
            self.end_headers()
            self.wfile.write(jpg)
            return
        if self.path.startswith("/ocr"):
            render = "render=1" in self.path
            return self._json(self._result(render=render))
        return self._json({"detail": "not found"}, 404)

    @staticmethod
    def _result(render: bool) -> dict:
        bubbles = [
            {"text": "HELLO THERE", "translated": "你好啊",
             "box": [[40, 40], [300, 90]], "score": 0.9},
            {"text": "SECOND LINE", "translated": "第二行",
             "box": [[40, 150], [300, 200]], "score": 0.9},
        ]
        out = {"success": True, "lang": "en", "bubble_count": len(bubbles),
               "text": "\n".join(b["text"] for b in bubbles),
               "translated": "\n".join(b["translated"] for b in bubbles),
               "bubbles": bubbles, "elapsed": 0.01}
        if render:
            if not _Handler.omit_image:
                out["image_base64"] = base64.b64encode(_fake_jpeg()).decode()
            out["render_stat"] = {"rendered": len(bubbles)}
        return out


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _Server:
    def __init__(self):
        self.port = _free_port()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", self.port), _Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *a):
        self.httpd.shutdown()
        self.httpd.server_close()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


# --------------------------------------------------------------------------
# 造一本「已经下好」的漫画
# --------------------------------------------------------------------------

def _make_page(path: Path, text: str) -> None:
    from PIL import Image, ImageDraw, ImageFont
    im = Image.new("RGB", (W, H), (255, 255, 255))
    dr = ImageDraw.Draw(im)
    try:
        font = ImageFont.truetype(tr.find_cjk_font(), 30)
    except Exception:  # noqa: BLE001
        font = ImageFont.load_default()
    dr.rectangle((30, 30, 310, 100), outline=(0, 0, 0), width=2)
    dr.text((44, 52), text, fill=(0, 0, 0), font=font)
    im.save(path)


def _build_manga(root: Path, chapters=(1.0, 2.0), pages: int = 3) -> core.MangaInfo:
    info = core.MangaInfo(title="测试漫画", url=core.BASE + "/manhwa/test-manga",
                          slug="test-manga")
    for n in chapters:
        ch = core.Chapter(number=n, label=f"第 {core.fmt_chapter_number(n)} 话",
                          url=f"{core.BASE}/manhwa/test-manga/ch-{n}", slug=f"ch-{n}")
        info.chapters.append(ch)
        folder = root / core.safe_name(info.title) / core.safe_name(ch.folder_name)
        folder.mkdir(parents=True, exist_ok=True)
        for i in range(1, pages + 1):
            _make_page(folder / f"{i:03d}.jpg", f"PAGE {i}")
    return info


# --------------------------------------------------------------------------
# 测试
# --------------------------------------------------------------------------

class TestBridge(unittest.TestCase):
    def test_health_and_describe(self):
        with _Server() as srv:
            eng = bridge.LocalEngine(bridge.LocalOptions(url=srv.url))
            info = eng.check()
            self.assertIn("fake", info)
            self.assertIn(srv.url, info)

    def test_no_service_gives_actionable_error(self):
        eng = bridge.LocalEngine(bridge.LocalOptions(url="http://127.0.0.1:1", retries=0))
        with self.assertRaises(bridge.BridgeError) as cm:
            eng.check()
        msg = str(cm.exception)
        self.assertIn("python app.py", msg)      # 得告诉人怎么启动

    def test_read_page_returns_translated_rows(self):
        with _Server() as srv:
            eng = bridge.LocalEngine(bridge.LocalOptions(url=srv.url))
            lang, rows, n, img = eng.read_page_bytes(b"x" * 64, "p.jpg", size=(W, H))
            self.assertEqual(lang, "en")
            self.assertEqual([r[2] for r in rows], ["你好啊", "第二行"])
            self.assertEqual(rows[0][0], (40, 40, 300, 90))   # 两点坐标 → 矩形
            self.assertIsNone(img)

    def test_hq_polls_until_done(self):
        with _Server() as srv:
            eng = bridge.LocalEngine(bridge.LocalOptions(
                url=srv.url, hq=True, poll_interval=0.05))
            lang, rows, _n, _img = eng.read_page_bytes(b"x" * 64, "p.jpg", size=(W, H))
            self.assertEqual(len(rows), 2)
            self.assertEqual(eng.hq_pages, 1)

    def test_service_render_returns_image(self):
        with _Server() as srv:
            eng = bridge.LocalEngine(bridge.LocalOptions(url=srv.url))
            _l, _r, _n, img = eng.read_page_bytes(
                b"x" * 64, "p.jpg", size=(W, H), want_image=True)
            self.assertTrue(img and img[:2] == b"\xff\xd8")   # JPEG 头

    def test_box_normalization(self):
        self.assertEqual(bridge._box_of([[10, 20], [90, 60]]), (10, 20, 90, 60))
        # 四角点形态也要认
        self.assertEqual(bridge._box_of([[10, 20], [90, 20], [90, 60], [10, 60]]),
                         (10, 20, 90, 60))
        # 扁平四元组
        self.assertEqual(bridge._box_of([10, 20, 90, 60]), (10, 20, 90, 60))
        # 退化框丢掉
        self.assertIsNone(bridge._box_of([[10, 20], [11, 21]]))
        self.assertIsNone(bridge._box_of(None))

    def test_rows_skip_untranslated(self):
        obj = {"bubbles": [
            {"text": "A", "translated": "", "box": [[1, 1], [50, 50]]},
            {"text": "", "translated": "空", "box": [[1, 1], [50, 50]]},
            {"text": "B", "translated": "乙", "box": [[1, 1], [50, 50]]},
        ]}
        rows = bridge.result_to_rows(obj, (100, 100))
        self.assertEqual([r[1] for r in rows], ["B"])

    def test_multipart_body_shape(self):
        body, ctype = bridge._encode_multipart(
            {"a": "1"}, [("file", "x.jpg", b"DATA", "image/jpeg")])
        self.assertIn("boundary=", ctype)
        self.assertIn(b'name="file"; filename="x.jpg"', body)
        self.assertIn(b"DATA", body)
        self.assertTrue(body.endswith(b"--\r\n"))


class TestPipelineSelection(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.info = _build_manga(self.root, chapters=(1.0, 2.0, 3.0, 4.5))

    def tearDown(self):
        self.tmp.cleanup()

    def _pipe(self, **kw):
        opt = pipe.PipelineOptions(out_dir=self.root, engine="local")
        for k, v in kw.items():
            setattr(opt, k, v)
        return pipe.Pipeline(opt, log=lambda m: None)

    def test_pick_range(self):
        p = self._pipe()
        picked = p.pick(self.info, "2-3")
        self.assertEqual([c.number for c in picked], [2.0, 3.0])

    def test_pick_mixed_spec(self):
        p = self._pipe()
        picked = p.pick(self.info, "1,4.5")
        self.assertEqual([c.number for c in picked], [1.0, 4.5])

    def test_pick_all_when_empty(self):
        p = self._pipe()
        self.assertEqual(len(p.pick(self.info, "")), 4)

    def test_pick_unknown_raises_with_hint(self):
        p = self._pipe()
        with self.assertRaises(ValueError) as cm:
            p.pick(self.info, "99")
        self.assertIn("可用", str(cm.exception))

    def test_pick_keeps_ascending_order(self):
        p = self._pipe()
        picked = p.pick(self.info, "4.5,1")
        self.assertEqual([c.number for c in picked], [1.0, 4.5])


class TestPipelineRun(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.info = _build_manga(self.root, chapters=(1.0, 2.0))

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, srv, **kw):
        opt = pipe.PipelineOptions(out_dir=self.root, engine="local",
                                   local_url=srv.url, tr_jobs=2)
        for k, v in kw.items():
            setattr(opt, k, v)
        p = pipe.Pipeline(opt, log=lambda m: None)
        return p, p.run(self.info, p.pick(self.info, opt.chapters))

    def test_end_to_end_outputs(self):
        with _Server() as srv:
            _p, rep = self._run(srv, chapters="1-2")
        self.assertEqual(len(rep.ok_chapters), 2)
        self.assertEqual(rep.pages, 6)
        self.assertEqual(rep.blocks, 12)          # 每页 2 个气泡
        root = self.root / core.safe_name(self.info.title)
        done = root / pipe.DONE_DIR

        # 每话一个 CBZ
        for n in ("Chapter 1.cbz", "Chapter 2.cbz"):
            cbz = done / n
            self.assertTrue(cbz.is_file(), f"缺 {n}")
            with zipfile.ZipFile(cbz) as z:
                names = [x for x in z.namelist() if x.endswith(".jpg")]
                self.assertEqual(len(names), 3)
                self.assertIn("ComicInfo.xml", z.namelist())
                # 页码必须是 001 起、三位补零（阅读器按名排序）
                self.assertEqual(sorted(names), ["001.jpg", "002.jpg", "003.jpg"])

        # 合集
        self.assertIsNotNone(rep.merged_cbz)
        with zipfile.ZipFile(rep.merged_cbz) as z:
            names = sorted(x for x in z.namelist() if x.endswith(".jpg"))
            self.assertEqual(len(names), 6)
            self.assertEqual(names[0], "001-001.jpg")
            self.assertEqual(names[-1], "002-003.jpg")

        # 中文散图还在（keep_images 默认 True）
        zh = root / "Chapter 1" / tr.OUT_DIR_NAME
        self.assertEqual(len(tr.list_page_images(zh, exclude_out=False)), 3)

        # 每话同时产出可下载 TXT 译文，章节目录保留原文对照所需的原图
        txt = done / "Chapter 1.txt"
        self.assertTrue(txt.is_file())
        self.assertTrue(txt.read_text(encoding="utf-8").strip())
        self.assertTrue((root / "Chapter 1" / "001.jpg").is_file())
        self.assertTrue((root / "Chapter 1" / core.SOURCE_META_NAME).is_file())

        # 报告
        rep_file = root / pipe.REPORT_NAME
        self.assertTrue(rep_file.is_file())
        data = json.loads(rep_file.read_text(encoding="utf-8"))
        self.assertEqual(data["pages"], 6)
        self.assertEqual(len(data["chapters"]), 2)
        self.assertTrue(data["chapters"][0]["cbz"].endswith("Chapter 1.cbz"))

    def test_rendered_pages_really_replaced(self):
        """嵌字必须**真的改图**：产物不能和原图逐字节相同。"""
        with _Server() as srv:
            self._run(srv, chapters="1")
        root = self.root / core.safe_name(self.info.title) / "Chapter 1"
        src = (root / "001.jpg").read_bytes()
        out = (root / tr.OUT_DIR_NAME / "001.jpg").read_bytes()
        self.assertNotEqual(src, out)

    def test_no_merge_and_no_cbz(self):
        with _Server() as srv:
            _p, rep = self._run(srv, chapters="1", merge=False, pack_cbz=False)
        done = self.root / core.safe_name(self.info.title) / pipe.DONE_DIR
        self.assertIsNone(rep.merged_cbz)
        self.assertFalse(done.exists() and any(done.iterdir()))

    def test_partial_selection(self):
        with _Server() as srv:
            _p, rep = self._run(srv, chapters="2")
        self.assertEqual(len(rep.outcomes), 1)
        self.assertEqual(rep.outcomes[0].chapter.number, 2.0)
        self.assertEqual(rep.pages, 3)

    def test_dry_run_touches_nothing(self):
        with _Server() as srv:
            p = pipe.Pipeline(pipe.PipelineOptions(
                out_dir=self.root, engine="local", local_url=srv.url, dry_run=True),
                log=lambda m: None)
            rep = p.run(self.info, p.pick(self.info, "1-2"))
        self.assertEqual(rep.outcomes, [])
        self.assertFalse((self.root / core.safe_name(self.info.title) / pipe.DONE_DIR).exists())

    def test_service_render_uses_server_image(self):
        with _Server() as srv:
            self._run(srv, chapters="1", local_render="service")
        zh = (self.root / core.safe_name(self.info.title) / "Chapter 1" / tr.OUT_DIR_NAME)
        # 服务端出图统一存成 .jpg（它的汉化图就是 JPEG）
        self.assertTrue((zh / "001.jpg").is_file())

    def test_service_render_falls_back_when_no_image(self):
        """服务答应了出图却没给图 —— 不能整页留白，要退回自己渲染。"""
        _Handler.omit_image = True
        try:
            with _Server() as srv:
                self._run(srv, chapters="1", local_render="service")
        finally:
            _Handler.omit_image = False
        zh = (self.root / core.safe_name(self.info.title) / "Chapter 1" / tr.OUT_DIR_NAME)
        out = zh / "001.jpg"
        self.assertTrue(out.is_file())
        src = (self.root / core.safe_name(self.info.title) / "Chapter 1" / "001.jpg").read_bytes()
        self.assertNotEqual(out.read_bytes(), src)      # 确实被重画过

    def test_stop_flag_breaks_loop(self):
        with _Server() as srv:
            opt = pipe.PipelineOptions(out_dir=self.root, engine="local", local_url=srv.url)
            p = pipe.Pipeline(opt, log=lambda m: None, stop_flag=lambda: True)
            rep = p.run(self.info, p.pick(self.info, "1-2"))
        self.assertTrue(rep.stopped)
        self.assertEqual(len(rep.outcomes), 0)

    def test_service_down_marks_chapter_failed(self):
        """服务挂了不能让整条流水线崩掉：该话记失败，报告里能看出来。"""
        opt = pipe.PipelineOptions(out_dir=self.root, engine="local",
                                   local_url="http://127.0.0.1:1")
        p = pipe.Pipeline(opt, log=lambda m: None)
        # 关掉兜底，让失败立刻暴露。
        # 注意：光设 engine=local 不够 —— 本地服务连不上时翻译器会**故意**降级到
        # RapidOCR + 免费翻译接口，装了 rapidocr-onnxruntime 的机器上这条路会真的
        # 跑通，于是「该失败」变成「成功」。所以这里把兜底那条路直接钉死，
        # 让用例只测它自己要测的东西：服务不可用时该话记失败、且原因可读。
        def _no_fallback(path, o):
            raise tr.TranslateError("兜底被测试禁用")

        p.translator()._ask_page_ocr = _no_fallback  # type: ignore[method-assign]
        topt = p.translate_options()
        self.assertEqual(topt.engine, "local")
        rep = p.run(self.info, p.pick(self.info, "1"))
        self.assertEqual(len(rep.failed_chapters), 1)
        self.assertIn("翻译失败", rep.failed_chapters[0].error)


class _SiteHandler(BaseHTTPRequestHandler):
    """假站点：列表分页 + 章节一半在 <a>、一半在 <select><option>。"""

    protocol_version = "HTTP/1.1"
    hits = []              # 上游被打了几次（只记列表页）

    def log_message(self, *a):
        pass

    def _send(self, body: str, code: int = 200):
        b = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        p = self.path.split("?")[0]
        if p == "/list-manga" or p.startswith("/list-manga/page/"):
            _SiteHandler.hits.append(p)
            page = int(p.rsplit("/", 1)[1]) if "/page/" in p else 1
            cards = "".join(
                f'<div class="card"><a href="/manhwa/book{i}">'
                f'<img src="/cover/{i}.jpg">Book {i}</a></div>'
                for i in range((page - 1) * 3 + 1, page * 3 + 1))
            return self._send(f"<html><body><div class='grid'>{cards}</div></body></html>")
        if p.startswith("/manhwa/book") and p.count("/") == 2:
            return self._send(MANGA_HTML)
        return self._send("not found", code=404)


MANGA_HTML = """<html><body><h1>Long Book</h1><div class="info">共 6 话</div>
<select>""" + "".join(
    f'<option value="/manhwa/book1/{n}">Chapter {n}</option>' for n in (4, 5, 6)) + """</select>
<ul>""" + "".join(
    f'<li><a href="/manhwa/book1/{n}">Chapter {n}</a></li>' for n in (1, 2, 3)) + """</ul>
</body></html>"""


class _Site:
    def __init__(self):
        self.port = _free_port()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", self.port), _SiteHandler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        _SiteHandler.hits = []
        self.thread.start()
        return self

    def __exit__(self, *a):
        self.httpd.shutdown()
        self.httpd.server_close()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


class TestBrowseAndChapters(unittest.TestCase):
    """翻页取列表 + 章节解析。这两块直接决定「选漫画」和「选话」能不能用。"""

    def setUp(self):
        self._old_base = core.BASE
        pipe.BROWSE.clear()
        pipe.CHAPTERS.clear()
        self._old_gap = pipe.BROWSE.gap

    def tearDown(self):
        core.BASE = self._old_base
        pipe.BROWSE.gap = self._old_gap
        pipe.BROWSE.clear()
        pipe.CHAPTERS.clear()

    def _pipe(self):
        return pipe.Pipeline(pipe.PipelineOptions(out_dir="/tmp/none"), log=lambda m: None)

    def test_browse_pages_differ_and_cache_short_circuits(self):
        with _Site() as site:
            core.BASE = site.url
            p = self._pipe()
            r1 = p.browse_page(1)
            r2 = p.browse_page(2)
            self.assertEqual([x["title"] for x in r1["items"]],
                             ["Book 1", "Book 2", "Book 3"])
            self.assertEqual([x["title"] for x in r2["items"]],
                             ["Book 4", "Book 5", "Book 6"])
            self.assertFalse(r1["cached"])
            self.assertTrue(r1["has_more"])

            before = len(_SiteHandler.hits)
            r1b = p.browse_page(1)          # 再点回第 1 页
            self.assertTrue(r1b["cached"])
            self.assertEqual(len(_SiteHandler.hits), before, "缓存命中不该再打站点")

    def test_browse_is_rate_limited_and_remembers_path(self):
        # 常量本身也断言一下，免得有人把间隔调成 0 还觉得「测试过了」
        self.assertEqual(pipe.BROWSE_TTL, 600.0)
        self.assertEqual(pipe.BROWSE_MIN_GAP, 1.5)
        with _Site() as site:
            core.BASE = site.url
            pipe.BROWSE.gap = 0.3           # 机制照测，但别让整个测试卡 3 秒
            p = self._pipe()
            p.browse_page(1)
            t0 = time.time()
            p.browse_page(2)                # 未缓存 → 必须等够间隔
            waited = time.time() - t0
            self.assertGreaterEqual(waited, 0.25, f"没有节流，只等了 {waited:.2f}s")
            # 每页只打 1 次上游（路径被记住），不是每次试 4 个路径
            self.assertEqual(len(_SiteHandler.hits), 2, _SiteHandler.hits)

    def test_chapters_come_from_anchor_and_option(self):
        with _Site() as site:
            core.BASE = site.url
            info = self._pipe().chapters(site.url + "/manhwa/book1")
            self.assertEqual([c.number for c in info.chapters], [1, 2, 3, 4, 5, 6],
                             "只解析到 <a> 里的章节，<option> 里的漏了")
            self.assertEqual(info.declared_chapters, 6)

    def test_declared_total_exposed_for_ui(self):
        with _Site() as site:
            core.BASE = site.url
            info = self._pipe().chapters(site.url + "/manhwa/book1")
            self.assertEqual(info.declared_chapters, 6)
            self.assertEqual(len(info.chapters), info.declared_chapters)

    def test_chapters_cached(self):
        with _Site() as site:
            core.BASE = site.url
            p = self._pipe()
            a = p.chapters(site.url + "/manhwa/book1")
            b = p.chapters(site.url + "/manhwa/book1")
            self.assertEqual(len(a.chapters), len(b.chapters))


if __name__ == "__main__":
    unittest.main(verbosity=2)