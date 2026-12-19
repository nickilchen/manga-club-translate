# -*- coding: utf-8 -*-
"""多源站、章节下载匹配校验、书架来源映射与 TXT 输出的回归测试。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import manga18_dl as core        # noqa: E402
import manga_reader as reader    # noqa: E402
import site_sources              # noqa: E402

PNG = (b"\x89PNG\r\n\x1a\n" + b"0" * 96)


# --------------------------------------------------------------------------
# 1. 章节匹配校验：选 79 不能接受 chapter-1 的图
# --------------------------------------------------------------------------
def test_chapter_number_from_url():
    assert core.chapter_number_from_url("https://x/manga/demo/chapter-79") == 79.0
    assert core.chapter_number_from_url("https://x/manga/demo/chapters/chapter-79/") == 79.0
    assert core.chapter_number_from_url("https://x/manga/demo/148-5") == 148.5
    assert core.chapter_number_from_url("https://x/manga/secret-class-2") is None


def test_chapter_mismatch_blocks_other_chapter_images():
    page = "https://manga18fx.com/manga/demo/chapter-79"
    wrong = [f"https://cdn.example/manga/demo/chapter-1/{i:03d}.jpg" for i in range(1, 9)]
    right = [f"https://cdn.example/manga/demo/chapter-79/{i:03d}.jpg" for i in range(1, 5)]
    assert core.chapter_url_mismatch(wrong[0], page)
    # 全是别话：拒绝而不是退化为「原样返回」
    assert core.select_page_images(wrong, page) == []
    # 混合：只取当前话
    assert core.select_page_images(wrong + right, page) == right
    # 同话不同分组（79-2）不算冲突
    assert not core.chapter_url_mismatch(
        "https://cdn.example/manga/demo/chapter-79-2/001.jpg", page)


def test_canonical_points_to_other_chapter_rejected():
    html = ('<html><head><link rel="canonical" '
            'href="https://manga18fx.com/manga/demo/chapter-1"></head><body></body></html>')

    class Fake:
        def get_text(self, url, referer=""):
            return html

    scraper = core.Manga18(client=Fake(), base="https://manga18fx.com")
    with pytest.raises(core.SiteError) as ei:
        scraper.chapter_images("https://manga18fx.com/manga/demo/chapter-79")
    assert "不符" in str(ei.value)


def test_get_image_retries_html_with_other_referer(monkeypatch):
    c = core.Client(base="https://manga18fx.com")
    seen = []

    def fake_get_bytes(url, referer=""):
        seen.append((url, referer))
        if len(seen) == 1:
            return b"<!DOCTYPE html><html>Just a moment...</html>" + b" " * 80
        return PNG

    monkeypatch.setattr(c, "get_bytes", fake_get_bytes)
    monkeypatch.setattr(core.time, "sleep", lambda _s: None)
    data = c.get_image("https://cdn.manga18fx.com/manga/demo/chapter-79/001.jpg",
                       referer="https://manga18fx.com/manga/demo/chapter-79")
    assert data == PNG
    assert len(seen) == 2
    assert seen[0][1] != seen[1][1], "第二次应换 Referer"


def test_get_image_uses_alternate_host(monkeypatch):
    c = core.Client(base="https://manga18fx.com")
    calls = []

    def fake_get_bytes(url, referer=""):
        calls.append(url)
        if "cdn." in url:
            return b"<html>blocked</html>" + b" " * 80
        return PNG

    monkeypatch.setattr(c, "get_bytes", fake_get_bytes)
    monkeypatch.setattr(core.time, "sleep", lambda _s: None)
    c.get_image("https://cdn.manga18fx.com/manga/demo/chapter-79/001.jpg",
                referer="https://manga18fx.com/manga/demo/chapter-79",
                alt_urls=["https://manga18fx.com/manga/demo/chapter-79/001.jpg"])
    assert any("cdn." in u for u in calls)
    assert any("cdn." not in u for u in calls)


# --------------------------------------------------------------------------
# 2. 多源站注册表
# --------------------------------------------------------------------------
def test_sources_registry_builtin_switch_add_remove(tmp_path, monkeypatch):
    monkeypatch.delenv("MANGA_SOURCES", raising=False)
    monkeypatch.delenv("MANGA_SOURCE", raising=False)
    reg = site_sources.Registry(tmp_path / ".sources.json",
                                initial_base="https://manga18fx.com")
    assert len(reg.items()) >= 2
    assert reg.active_item()["id"] == "manga18fx"

    reg.activate("manga18club")
    assert reg.base() == "https://manga18.club"
    assert reg.cdn() == "https://cdn.manga18.club"

    item = reg.add("我的镜像", "https://mirror.example.com", cdn="https://img.example.com",
                   activate=True)
    assert item["builtin"] is False and reg.active_item()["id"] == item["id"]
    assert reg.is_allowed_url("https://img.example.com/manga/a/chapter-1/01.jpg")
    assert not reg.is_allowed_url("https://evil.example.com/a.jpg")

    # 重启后仍记得自定义源站和当前选中项
    reg2 = site_sources.Registry(tmp_path / ".sources.json")
    assert reg2.active_item()["id"] == item["id"]
    assert any(s["base"] == "https://mirror.example.com" for s in reg2.items())

    with pytest.raises(site_sources.SourceError):
        reg2.add("dup", "https://mirror.example.com")
    with pytest.raises(site_sources.SourceError):
        reg2.remove("manga18fx")
    reg2.remove(item["id"])
    assert reg2.active_item()["id"] in ("manga18fx", "manga18club")


def test_sources_registry_env_appends_without_duplicates(tmp_path, monkeypatch):
    monkeypatch.setenv("MANGA_SOURCES",
                       "镜像A=https://mirror.example.com,https://manga18fx.com")
    monkeypatch.delenv("MANGA_SOURCE", raising=False)
    reg = site_sources.Registry(tmp_path / ".sources.json")
    bases = [s["base"] for s in reg.items()]
    assert "https://mirror.example.com" in bases
    assert bases.count("https://manga18fx.com") == 1


def test_core_set_active_source_changes_globals():
    old_b, old_c = core.BASE, core.CDN
    try:
        core.set_active_source("https://mirror.example.com", "https://img.example.com")
        assert core.BASE == "https://mirror.example.com" and core.CDN == "https://img.example.com"
        s = core.Manga18(base=core.BASE, cdn=core.CDN)
        assert s.base == "https://mirror.example.com" and s.cdn == "https://img.example.com"
    finally:
        core.set_active_source(old_b, old_c)


# --------------------------------------------------------------------------
# 3. 书架映射：源站章节名 / 原图与译文都在
# --------------------------------------------------------------------------
def test_reader_uses_manifest_chapter_mapping(tmp_path):
    m = tmp_path / "Demo"
    ch = m / "Chapter 79"
    zh = ch / "_zh"
    zh.mkdir(parents=True)
    (ch / "001.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 60)
    (ch / "002.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 60)
    (zh / "001.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"1" * 60)
    (m / core.MANGA_META_NAME).write_text(
        '{"title":"Demo","url":"https://manga18fx.com/manga/demo",'
        '"source_id":"manga18fx","source_name":"Manga18FX",'
        '"source_base":"https://manga18fx.com",'
        '"chapters":{"79":{"number":79,"label":"Chapter 79","slug":"chapter-79",'
        '"url":"https://manga18fx.com/manga/demo/chapter-79"}}}',
        encoding="utf-8")

    det = reader.manga_detail(tmp_path, "Demo")
    assert det["source"]["id"] == "manga18fx"
    c = det["chapters"][0]
    assert c["number"] == 79.0 and c["label"] == "Chapter 79"
    assert c["source_url"].endswith("/chapter-79")
    assert c["src_pages"] == 2 and c["zh_pages"] == 1

    zh_info = reader.chapter_pages(tmp_path, "Demo", 79, "zh")
    assert zh_info["chapter_label"] == "Chapter 79"
    assert zh_info["src_available"] is True and zh_info["zh_available"] is True
    src_info = reader.chapter_pages(tmp_path, "Demo", 79, "src")
    assert src_info["variant"] == "src" and src_info["count"] == 2

    lib = reader.scan_library(tmp_path, use_cache=False)
    assert lib[0]["source_id"] == "manga18fx"


def test_webui_has_source_controls_and_never_silent_open_reader():
    html = (SRC / "webui.html").read_text(encoding="utf-8")
    for token in ('id="optSource"', "switchSource(", "addSource(", "/api/sources"):
        assert token in html
    assert "window.location.href = href" in html
    # 源站漫画预览：入口按钮 + 预览弹窗 + 章节原图预览（在线解析不下载）
    for token in ('id="btnSourcePreview"', "openSourcePreview()", 'id="sourceModal"',
                  'id="spCover"', 'id="spChapters"', "openSourceChapterPreview(",
                  "/api/read/online"):
        assert token in html, token
    reader_html = (SRC / "reader.html").read_text(encoding="utf-8")
    assert "chapterLabel(" in reader_html and "对照原画" in reader_html


def test_parse_description_meta_variants():
    assert core.parse_description(
        '<meta property="og:description" content="一场 &amp; 冒险">') == "一场 & 冒险"
    assert core.parse_description(
        '<meta content="逆序属性简介" name="description">') == "逆序属性简介"
    assert core.parse_description("<html><body>没有简介</body></html>") == ""
    long = "字" * 900
    assert len(core.parse_description(f'<meta name="description" content="{long}">')) == 600


def test_preview_manga_payload_and_endpoint(monkeypatch):
    import webapp

    info = core.MangaInfo(
        title="Demo", url="https://manga18fx.com/manga/demo", slug="demo",
        cover="https://manga18fx.com/cover.webp",
        chapters=[
            core.Chapter(1, "Chapter 1", "https://manga18fx.com/manga/demo/chapter-1", "chapter-1"),
            core.Chapter(79, "Chapter 79", "https://manga18fx.com/manga/demo/chapter-79", "chapter-79"),
        ],
        declared_chapters=88, description="漫画简介",
    )
    monkeypatch.setattr(webapp.SOURCES, "active_item", lambda: {
        "id": "manga18fx", "name": "Manga18FX",
        "base": "https://manga18fx.com", "kind": "manga", "cdn": ""})

    class FakePipe:
        def chapters(self, url):
            assert url == info.url
            return info

    monkeypatch.setattr(webapp, "_pipeline", lambda cookie="", proxy="": FakePipe())
    d = webapp.api_preview_manga(info.url, cookie="cf=1", proxy="")
    assert d["title"] == "Demo" and d["description"] == "漫画简介"
    assert d["total"] == 2 and d["declared"] == 88
    assert d["first"] == "Chapter 1" and d["latest"] == "Chapter 79"
    assert d["source"]["id"] == "manga18fx"
    assert d["cover_proxy"].startswith("/api/cover?url=")
    assert "cookie=cf%3D1" in d["cover_proxy"]
    assert d["chapters"][-1]["number"] == 79 and d["chapters"][-1]["url"].endswith("chapter-79")

    # 章节接口也带同一份预览信息，前端选中漫画即可立即预览
    d2 = webapp.api_chapters(info.url, cookie="cf=1", proxy="")
    assert d2["source"]["name"] == "Manga18FX" and d2["cover_proxy"] == d["cover_proxy"]


# --------------------------------------------------------------------------
# 5. 源站访问：浏览器指纹与 Cloudflare 拦截页识别、布局底部对齐
# --------------------------------------------------------------------------
def test_client_detects_cloudflare_interstitial_and_1034(monkeypatch):
    c = core.Client(base="https://manga18fx.com")
    monkeypatch.setattr(c, "request", lambda *a, **k: b"<html><title>Just a moment...</title></html>")
    with pytest.raises(core.SiteError) as ei:
        c.get_text("https://manga18fx.com/")
    assert "Cloudflare" in str(ei.value)
    hint = core.Client._challenge_hint("<h1>Error 1034</h1> Edge IP Restricted")
    assert "Error 1034" in hint
    assert core.Client._challenge_hint("<html><title>Normal page</title></html>") == ""


def test_client_uses_browser_impersonation_session(monkeypatch):
    class Resp:
        status_code = 200
        content = b"<html>ok</html>"

    calls = []

    class Sess:
        def request(self, method, url, **kw):
            calls.append((method, url, kw.get("headers", {}).get("User-Agent", "")))
            return Resp()

    class Mod:
        @staticmethod
        def Session(**kw):
            calls.append(("session", kw.get("impersonate"), kw.get("proxies")))
            return Sess()

    c = core.Client(proxy="http://127.0.0.1:7890")
    c._curl_mod = Mod()
    assert c.request("https://manga18fx.com/") == b"<html>ok</html>"
    assert calls[0] == ("session", "chrome",
                        {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"})
    assert calls[1][0] == "GET" and "Chrome" in calls[1][2]


def test_webui_aligns_both_cards_bottom():
    html = (SRC / "webui.html").read_text(encoding="utf-8")
    assert "align-items:stretch" in html
    assert ".wrap > .card:first-child .browsebar{margin-top:auto}" in html
    assert "未通过访问校验" not in html, "失败提示不应硬编码 403，应展示实际错误原因"


# --------------------------------------------------------------------------
# 5. 源站访问：浏览器指纹与 Cloudflare 拦截页识别、布局底部对齐
# --------------------------------------------------------------------------
def test_client_detects_cloudflare_interstitial_and_1034(monkeypatch):
    c = core.Client(base="https://manga18fx.com")
    monkeypatch.setattr(c, "request", lambda *a, **k: b"<html><title>Just a moment...</title></html>")
    with pytest.raises(core.SiteError) as ei:
        c.get_text("https://manga18fx.com/")
    assert "Cloudflare" in str(ei.value)
    hint = core.Client._challenge_hint("<h1>Error 1034</h1> Edge IP Restricted")
    assert "Error 1034" in hint
    assert core.Client._challenge_hint("<html><title>Normal page</title></html>") == ""


def test_client_uses_browser_impersonation_session(monkeypatch):
    class Resp:
        status_code = 200
        content = b"<html>ok</html>"

    calls = []

    class Sess:
        def request(self, method, url, **kw):
            calls.append((method, url, kw.get("headers", {}).get("User-Agent", "")))
            return Resp()

    class Mod:
        @staticmethod
        def Session(**kw):
            calls.append(("session", kw.get("impersonate"), kw.get("proxies")))
            return Sess()

    c = core.Client(proxy="http://127.0.0.1:7890")
    c._curl_mod = Mod()
    assert c.request("https://manga18fx.com/") == b"<html>ok</html>"
    assert calls[0] == ("session", "chrome",
                        {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"})
    assert calls[1][0] == "GET" and "Chrome" in calls[1][2]


def test_webui_aligns_both_cards_bottom():
    html = (SRC / "webui.html").read_text(encoding="utf-8")
    assert "align-items:stretch" in html
    assert ".wrap > .card:first-child .browsebar{margin-top:auto}" in html
    assert "未通过访问校验" not in html, "失败提示不应硬编码 403，应展示实际错误原因"
