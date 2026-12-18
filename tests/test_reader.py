# -*- coding: utf-8 -*-
"""在线阅读后端测试：书架扫描、章节页、进度、图片代理（含 SSRF 防护）。

全部离线：图片用一个本地 HTTP 服务提供，不访问真实站点。
"""

from __future__ import annotations

import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import manga18_dl as core  # noqa: E402
import manga18_translate as tr  # noqa: E402
import manga_reader as reader  # noqa: E402

PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000a49444154789c63000100000500010d0a2db40000000049454e44ae426082"
)


# --------------------------------------------------------------------------
# 本地图床
# --------------------------------------------------------------------------
class _Hits:
    def __init__(self) -> None:
        self.png = 0
        self.html = 0


HITS = _Hits()


class ImgHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path.startswith("/a.png"):
            HITS.png += 1
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(PNG)))
            self.end_headers()
            self.wfile.write(PNG)
        elif self.path.startswith("/a.html"):
            HITS.html += 1
            body = b"<html><body>not an image</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()


@pytest.fixture(scope="module")
def img_server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), ImgHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


# --------------------------------------------------------------------------
# 临时书架
# --------------------------------------------------------------------------
@pytest.fixture()
def lib(tmp_path: Path) -> Path:
    m = tmp_path / "Demo Manga"
    for n, pages in ((1, 3), (2, 2)):
        cd = m / f"Chapter {n}"
        cd.mkdir(parents=True)
        for i in range(1, pages + 1):
            (cd / f"{i:03d}.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 60)
    zh = m / "Chapter 2" / tr.OUT_DIR_NAME
    zh.mkdir()
    (zh / "001.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 60)
    return tmp_path


def test_scan_library(lib: Path):
    items = reader.scan_library(lib, use_cache=False)
    assert len(items) == 1
    it = items[0]
    assert it["title"] == "Demo Manga"
    assert it["chapters"] == 2
    assert it["pages"] == 5
    assert it["translated_chapters"] == 1
    assert it["first"] == "1" and it["latest"] == "2"
    assert it["cover"].startswith("/api/img?rel=")


def test_manga_detail_and_pages(lib: Path):
    d = reader.manga_detail(lib, "Demo Manga")
    assert [c["number"] for c in d["chapters"]] == [1.0, 2.0]
    assert d["chapters"][1]["has_zh"] is True
    assert d["chapters"][1]["pages"] == 2

    zh = reader.chapter_pages(lib, "Demo Manga", 2, "zh")
    assert zh["variant"] == "zh" and zh["count"] == 1 and zh["translated"]
    src = reader.chapter_pages(lib, "Demo Manga", 2, "src")
    assert src["variant"] == "src" and src["count"] == 2
    # 页序与尺寸字段（前端靠 w/h 精确占位）
    assert src["pages"][0]["name"] == "001.jpg"
    assert "w" in src["pages"][0] and "h" in src["pages"][0]
    assert src["pages"][0]["url"].startswith("/api/img?rel=")

    # 没有译文的章节，请求 zh 应退回原文而不是报错
    fallback = reader.chapter_pages(lib, "Demo Manga", 1, "zh")
    assert fallback["variant"] == "src" and fallback["zh_available"] is False


def test_missing_raises(lib: Path):
    with pytest.raises(reader.ReaderError):
        reader.manga_detail(lib, "不存在的漫画")
    with pytest.raises(reader.ReaderError):
        reader.chapter_pages(lib, "Demo Manga", 999, "zh")


def test_title_traversal_blocked(lib: Path):
    """书名字段来自 URL，不能让 `..` 指到产物目录外面去。"""
    for bad in ("..", "../etc", "a/b", "a\\b", "", "   "):
        with pytest.raises(reader.ReaderError):
            reader.manga_detail(lib, bad)
        with pytest.raises(reader.ReaderError):
            reader.chapter_pages(lib, bad, 1, "zh")


def test_progress_roundtrip(lib: Path):
    reader.save_progress(lib, "Demo Manga", 2, 3, 5)
    data = reader.read_progress(lib)
    item = data["items"]["Demo Manga"]
    assert item["chapter"] == 2.0 and item["page"] == 3 and item["total"] == 5
    assert (lib / reader.PROGRESS_NAME).is_file()

    # 覆盖写而不是追加
    reader.save_progress(lib, "Demo Manga", 1, 1, 3)
    assert reader.read_progress(lib)["items"]["Demo Manga"]["page"] == 1

    # 坏文件不该炸，返回空结构
    (lib / reader.PROGRESS_NAME).write_text("{不是 json", encoding="utf-8")
    assert reader.read_progress(lib)["items"] == {}


def test_ssrf_guard(monkeypatch):
    monkeypatch.setattr(core, "BASE", "https://manga18fx.com")
    monkeypatch.delenv("MANGA_PROXY_ALLOW_PRIVATE", raising=False)
    for bad in ("http://127.0.0.1/x.png", "http://169.254.169.254/latest/meta-data",
                "http://10.0.0.5/a.png", "http://192.168.1.2/a.png",
                "file:///etc/passwd", "ftp://example.com/a.png", ""):
        with pytest.raises(reader.ReaderError):
            reader.check_url(bad)


def test_proxy_allow_private(monkeypatch, img_server):
    """自建内网镜像：MANGA_PROXY_ALLOW_PRIVATE=1 时放行。"""
    monkeypatch.setenv("MANGA_PROXY_ALLOW_PRIVATE", "1")
    monkeypatch.setattr(core, "BASE", "https://manga18fx.com")
    reader.check_url(img_server + "/a.png")     # 不抛异常即通过


def test_fetch_image_and_cache(monkeypatch, img_server):
    # 把站点 base 指到本地，让 loopback 成为「可信 host」（模拟自建镜像）
    monkeypatch.setattr(core, "BASE", img_server)
    monkeypatch.delenv("MANGA_PROXY_ALLOW_PRIVATE", raising=False)
    reader._IMG_CACHE.clear()
    reader._IMG_CACHE_BYTES = 0

    data, ctype = reader.fetch_image(img_server + "/a.png")
    assert data == PNG and ctype == "image/png"
    hits = HITS.png
    data2, _ = reader.fetch_image(img_server + "/a.png")
    assert data2 == PNG and HITS.png == hits, "第二次应命中内存缓存"

    with pytest.raises(reader.ReaderError):
        reader.fetch_image(img_server + "/a.html")
    assert HITS.html == 1

    st = reader.cache_stats()
    assert st["entries"] >= 1 and st["bytes"] >= len(PNG)


def test_page_sort_key():
    assert tr.page_sort_key(Path("2.jpg")) < tr.page_sort_key(Path("10.jpg"))
    assert reader.chapter_number("Chapter 12.5") == 12.5
    assert reader.chapter_number("中文版") is None


# --------------------------------------------------------------------------
# 翻译完自动进书架：缓存失效
# --------------------------------------------------------------------------
def test_cache_hides_new_chapter_until_invalidated(lib: Path):
    """复现翻译完新话不出现：15 秒 TTL 内书架是旧的，清缓存后立刻可见。"""
    # 先扫一次，填满书架缓存（此时 2 话）
    first = reader.scan_library(lib)
    assert first[0]["chapters"] == 2

    # 模拟翻译流水线新写一话 Chapter 3（带译文）
    new = lib / "Demo Manga" / "Chapter 3"
    new.mkdir()
    (new / "001.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 60)
    zh = new / tr.OUT_DIR_NAME
    zh.mkdir()
    (zh / "001.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 60)

    # 缓存未失效：还是 2 话（这正是用户"翻完了却看不到"的现象）
    assert reader.scan_library(lib)[0]["chapters"] == 2

    # 失效后：3 话立刻可见
    reader.invalidate_cache(lib)
    after = reader.scan_library(lib)
    assert after[0]["chapters"] == 3
    assert after[0]["translated_chapters"] == 2


def test_invalidate_cache_all(lib: Path):
    """不传目录时清空所有书架缓存，不影响正确性。"""
    reader.scan_library(lib)
    reader.invalidate_cache()
    assert reader.scan_library(lib)[0]["title"] == "Demo Manga"


def test_invalidate_cache_only_target(lib: Path):
    """只清目标目录的缓存，另一本书不受影响（隔离性）。"""
    other = lib.parent / "Other"
    om = other / "Other Book" / "Chapter 1"
    om.mkdir(parents=True)
    (om / "001.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 60)

    reader.scan_library(lib)
    reader.scan_library(other)
    reader.invalidate_cache(lib)
    # 两本都还能正确扫出来（清缓存只影响旧条目，不丢数据）
    assert reader.scan_library(lib)[0]["title"] == "Demo Manga"
    assert reader.scan_library(other)[0]["title"] == "Other Book"


# --------------------------------------------------------------------------
# 书架管理：删除 / 重命名（含路径安全）
# --------------------------------------------------------------------------
def test_delete_chapter(lib: Path):
    m = lib / "Demo Manga"
    assert (m / "Chapter 2").is_dir()
    reader.delete_chapter(lib, "Demo Manga", 2)
    assert not (m / "Chapter 2").exists(), "第 2 话应被删掉"
    assert (m / "Chapter 1").is_dir(), "其它话不受影响"
    d = reader.manga_detail(lib, "Demo Manga")
    assert [c["number"] for c in d["chapters"]] == [1.0]


def test_delete_manga(lib: Path):
    assert (lib / "Demo Manga").is_dir()
    reader.delete_manga(lib, "Demo Manga")
    assert not (lib / "Demo Manga").exists()


def test_rename_manga(lib: Path):
    reader.save_progress(lib, "Demo Manga", 2, 1, 3)
    new = reader.rename_manga(lib, "Demo Manga", "Renamed Book")
    assert new == "Renamed Book"
    assert not (lib / "Demo Manga").exists()
    assert (lib / "Renamed Book" / "Chapter 1").is_dir()
    # 进度跟着迁到新书名
    prog = reader.read_progress(lib)["items"]
    assert "Renamed Book" in prog and "Demo Manga" not in prog
    # 深链/详情用新书名能取到
    assert reader.manga_detail(lib, "Renamed Book")["title"] == "Renamed Book"


def test_rename_to_existing_fails(lib: Path):
    (lib / "Other Book" / "Chapter 1").mkdir(parents=True)
    with pytest.raises(reader.ReaderError):
        reader.rename_manga(lib, "Demo Manga", "Other Book")
    assert (lib / "Demo Manga").is_dir(), "失败时原目录还在"


def test_manage_rejects_path_traversal(lib: Path):
    """书名带 / .. 等必须被拒绝，防止删/改名跑出产物目录。"""
    for bad in ("..", "../evil", "a/b", "a\\b", ""):
        with pytest.raises(reader.ReaderError):
            reader.delete_manga(lib, bad)
        with pytest.raises(reader.ReaderError):
            reader.rename_manga(lib, "Demo Manga", bad)
    assert (lib / "Demo Manga").is_dir(), "越界尝试不能删掉正常目录"


def test_delete_chapter_missing_raises(lib: Path):
    with pytest.raises(reader.ReaderError):
        reader.delete_chapter(lib, "Demo Manga", 999)


def test_reader_html_mobile_ready():
    """阅读页移动端适配：视口/安全区、底部工具条、id 不重复。"""
    import re
    html = (ROOT / "src" / "reader.html").read_text(encoding="utf-8")
    assert "viewport-fit=cover" in html
    for token in ("safe-area-inset-top", "safe-area-inset-bottom",
                  "safe-area-inset-left", "safe-area-inset-right"):
        assert token in html
    for bid in ("ptChapters", "ptVariant", "ptMode", "pager", "stage", "pgRange"):
        assert f'id="{bid}"' in html
    # 手机短边 <500 时禁用双页
    assert "function allowDouble()" in html
    assert "Math.min(window.innerWidth, window.innerHeight) >= 500" in html
    # 双击/捏合缩放与横向拖动
    assert "function toggleZoomAt" in html
    assert "touch-action:pan-x pan-y" in html
    ids = re.findall(r'\bid="([^"]+)"', html)
    dup = sorted({i for i in ids if ids.count(i) > 1})
    assert not dup, f"重复的 id: {dup}"
