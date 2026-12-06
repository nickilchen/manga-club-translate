# -*- coding: utf-8 -*-
"""nhentai 下载器的「失败记录 + 重新下载」回归测试（离线，不联网）

跑法：python tests/test_nhentai_errors.py

覆盖的东西都是真踩过或一眼能想到会踩的：
* 失败的页要落盘记下来，不能只在日志里飘一下
* 重试只补失败的页，且自动换一台图片服务器
* 重试修好了要从记录里清掉，没修好要累加次数
* 整本加载失败也算一种失败，重试时整本重来
* 断点续传不能把「下了一半的文件」当成已完成
* 同一页不能留两份不同扩展名的文件
* 记录文件坏了不能把下载器带崩
* 搜索：翻回看过的页要走缓存；总页数能从分页控件读出来才算真数
* 搜索历史：去重、置顶、有上限、写盘能读回来
"""

from __future__ import annotations

import json
import re
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import manga18_dl as m18
import nhentai_dl as nh


# --------------------------------------------------------------------------
# 假数据
# --------------------------------------------------------------------------

def fake_png(size: int = 2000) -> bytes:
    """一段「看起来像 PNG」的字节：头是 PNG 魔数，尾里有 IEND"""
    head = b"\x89PNG\r\n\x1a\n"
    tail = b"IEND\xaeB`\x82"
    return head + b"\x00" * max(0, size - len(head) - len(tail)) + tail


def truncated_png(size: int = 2000) -> bytes:
    """下了一半的 PNG：头对，尾巴没有 IEND"""
    return b"\x89PNG\r\n\x1a\n" + b"\x00" * (size - 8)


def fake_jpeg(size: int = 2000) -> bytes:
    head = b"\xff\xd8\xff\xe0"
    return head + b"\x00" * (size - len(head) - 2) + b"\xff\xd9"


HOST_IDX = {"i": 0, "i2": 1, "i3": 2, "i5": 3, "i7": 4}
_URL_RE = re.compile(r"https://(i\d?)\.nhentai\.net/galleries/\d+/(\d+)\.")


class FakeFetcher:
    """替代 Client.get_bytes：按 (服务器, 页码) 决定成功还是失败"""

    def __init__(self, fail_on: set) -> None:
        self.fail_on = set(fail_on)   # {(server_idx, page), ...}
        self.calls: list = []

    def __call__(self, url: str, referer: str = "", **kw) -> bytes:
        self.calls.append(url)
        m = _URL_RE.search(url)
        if not m:
            raise AssertionError(f"假下载器看不懂这个地址: {url}")
        server = HOST_IDX[m.group(1)]
        page = int(m.group(2))
        if (server, page) in self.fail_on:
            raise m18.SiteError(f"HTTP 404 (server={m.group(1)}, page={page})")
        return fake_png()

    def servers_tried(self, page: int) -> list:
        """某一页按什么顺序试过哪些服务器"""
        out = []
        for url in self.calls:
            m = _URL_RE.search(url)
            if m and int(m.group(2)) == page:
                idx = HOST_IDX[m.group(1)]
                if idx not in out:
                    out.append(idx)
        return out


def make_gallery(pages: int = 4) -> nh.Gallery:
    return nh.Gallery(
        id=123,
        media_id="456",
        title="Test Gallery",
        pages=pages,
        page_types=["j"] * pages,
    )


def make_downloader(tmp: Path, fail_on: set, cbz: bool = False, **kw):
    nh_client = nh.NHentai()
    fetcher = FakeFetcher(fail_on)
    nh_client.client.get_bytes = fetcher          # 顶掉联网那一步
    nh_client.load_gallery = lambda gid, save_html=False: make_gallery()
    dl = nh.NHentaiDownloader(
        out_dir=tmp, client=nh_client, jobs=2, cbz=cbz, log=lambda m: None, **kw
    )
    return dl, fetcher


# --------------------------------------------------------------------------
# 用例
# --------------------------------------------------------------------------

def test_failures_are_recorded(tmp: Path) -> None:
    """第 4 页在三台服务器上都挂了 -> 记进索引，且不打 CBZ"""
    dl, fetcher = make_downloader(tmp, fail_on={(0, 4), (1, 4), (2, 4)}, cbz=True)

    result = dl.download_gallery(123)

    assert result.ok == 3, f"应成功 3 页，实际 {result.ok}"
    assert result.fail == 1, f"应失败 1 页，实际 {result.fail}"
    assert result.failed_pages == [4], result.failed_pages
    assert result.cbz is None, "缺页时不该打包 CBZ（打出来看着像完整的）"
    assert result.success is False

    index_file = tmp / nh.ERROR_INDEX_NAME
    assert index_file.exists(), "失败记录没落盘"
    data = json.loads(index_file.read_text(encoding="utf-8"))
    entry = data["galleries"]["123"]
    assert entry["media_id"] == "456", entry
    assert [f["page"] for f in entry["failures"]] == [4], entry
    assert entry["failures"][0]["attempts"] == 1
    assert entry["failures"][0]["server"] == 1, "下次重试应该从第 2 台服务器开始"
    assert "404" in entry["failures"][0]["error"]

    # 第 4 页确实按顺序试了 i / i2 / i3
    assert fetcher.servers_tried(4) == [0, 1, 2], fetcher.servers_tried(4)
    print("  ✓ 失败页落盘 + 不打 CBZ + 服务器轮换顺序正确")


def test_succeeds_on_second_server(tmp: Path) -> None:
    """第 2 页只在第一台服务器上挂 -> 换台服务器就成功，不该记进失败清单"""
    dl, fetcher = make_downloader(tmp, fail_on={(0, 2)})

    result = dl.download_gallery(123)

    assert result.fail == 0 and result.ok == 4, (result.ok, result.fail)
    assert result.success is True
    assert not dl.error_index.has_work(123), "全都成功了不该留记录"
    assert fetcher.servers_tried(2) == [0, 1], fetcher.servers_tried(2)
    print("  ✓ 换服务器兜底生效，不留假失败记录")


def test_retry_fixes_and_clears(tmp: Path) -> None:
    """先全挂，再让重试成功 -> 补回页面 + 清掉记录 + 补打 CBZ"""
    dl, fetcher = make_downloader(tmp, fail_on={(0, 4), (1, 4), (2, 4)}, cbz=True)
    dl.download_gallery(123)
    assert (tmp / nh.ERROR_INDEX_NAME).exists()

    # 重试时从第 2 台服务器起步，让它成功
    fetcher.fail_on = set()
    results = dl.retry_failed(123)

    assert 123 in results, results
    r = results[123]
    assert r.fail == 0, r.failed_pages
    assert r.repaired == 1, f"应补回 1 页，实际 {r.repaired}"
    assert (tmp / "[123] Test Gallery" / "004.png").exists(), "第 4 页没补下来"
    assert not dl.error_index.has_work(), "补完后记录该清空"
    assert r.cbz is not None and r.cbz.exists(), "补齐后应该补打 CBZ"
    print("  ✓ 重试补齐 + 清记录 + 补打 CBZ")


def test_retry_counts_attempts(tmp: Path) -> None:
    """一直失败 -> 次数累加、服务器继续往前推"""
    dl, _ = make_downloader(tmp, fail_on={(s, 4) for s in range(5)})
    dl.download_gallery(123)
    dl.retry_failed(123)

    f = dl.error_index.failures(123)
    assert len(f) == 1 and f[0].page == 4, f
    assert f[0].attempts == 2, f"应累加到 2，实际 {f[0].attempts}"
    assert f[0].server == 2, f"第三次该换到第 3 台，实际 {f[0].server}"

    # 超过上限的页会被跳过
    results = dl.retry_failed(123, max_attempts=2)
    assert results == {}, "超过 max_attempts 时不该再试"
    assert dl.error_index.failures(123)[0].attempts == 2, "跳过的页次数不该变"
    print("  ✓ 重试次数累加 + max_attempts 生效")


def test_corrupt_file_is_redownloaded(tmp: Path) -> None:
    """断点续传：半截文件不能当成已完成"""
    folder = tmp / "[123] Test Gallery"
    folder.mkdir(parents=True)
    (folder / "002.png").write_bytes(truncated_png())   # 断了
    (folder / "003.png").write_bytes(fake_png())        # 好的

    dl, fetcher = make_downloader(tmp, fail_on=set())
    result = dl.download_gallery(123)

    assert result.ok == 4 and result.fail == 0, (result.ok, result.fail)
    assert 2 in [int(_URL_RE.search(u).group(2)) for u in fetcher.calls], "半截文件没被重下"
    assert 3 not in [int(_URL_RE.search(u).group(2)) for u in fetcher.calls], "好文件不该重下"
    print("  ✓ 半截文件会被重下，完整文件不会")


def test_sibling_extension_cleanup(tmp: Path) -> None:
    """同一页不能同时留着 001.jpg 和 001.png"""
    folder = tmp / "[123] Test Gallery"
    folder.mkdir(parents=True)
    (folder / "001.jpg").write_bytes(b"\xff\xd8\xff" + b"\x00" * 2000)  # 头对尾不对

    dl, _ = make_downloader(tmp, fail_on=set())
    dl.download_gallery(123)

    left = sorted(p.name for p in folder.glob("001.*"))
    assert left == ["001.png"], f"同页残留了多份: {left}"
    print("  ✓ 同页不同扩展名的残留会被清掉")


def test_gallery_level_error(tmp: Path) -> None:
    """整本加载失败也要记下来，重试时整本重来"""
    nh_client = nh.NHentai()
    fetcher = FakeFetcher(set())
    nh_client.client.get_bytes = fetcher
    state = {"ok": False}

    def load(gid, save_html=False):
        if not state["ok"]:
            raise m18.SiteError(f"无法加载画廊 {gid}: HTTP 503")
        return make_gallery()

    nh_client.load_gallery = load
    dl = nh.NHentaiDownloader(out_dir=tmp, client=nh_client, jobs=2, log=lambda m: None)

    result = dl.download_gallery(123)
    assert result.error and result.success is False
    assert dl.error_index.has_work(123), "整本失败没记下来"
    assert "整本失败" in "\n".join(dl.list_failures()), dl.list_failures()

    state["ok"] = True
    results = dl.retry_failed(123)
    assert results[123].fail == 0 and results[123].ok == 4, results
    assert not dl.error_index.has_work(), "整本重来成功后记录该清空"
    print("  ✓ 整本失败会记录，重试时整本重来")


def test_retry_uses_cached_media_id(tmp: Path) -> None:
    """站点又访问不了时，用记录里缓存的 media_id 也能重试"""
    dl, _ = make_downloader(tmp, fail_on={(0, 4), (1, 4), (2, 4)})
    dl.download_gallery(123)

    # 让 load_gallery 彻底不可用
    def broken(gid, save_html=False):
        raise m18.SiteError("站点访问不了")

    dl.client.load_gallery = broken
    dl.client.client.get_bytes = FakeFetcher(set())
    results = dl.retry_failed(123)

    assert results[123].fail == 0, results[123].failed_pages
    assert (tmp / "[123] Test Gallery" / "004.png").exists()
    print("  ✓ 站点挂了也能靠缓存的 media_id 重试")


def test_corrupt_index_file(tmp: Path) -> None:
    """记录文件写坏了不能把下载器带崩"""
    (tmp / nh.ERROR_INDEX_NAME).write_text("{ 这不是 json", encoding="utf-8")
    dl, _ = make_downloader(tmp, fail_on={(0, 4), (1, 4), (2, 4)})

    result = dl.download_gallery(123)   # 不该抛异常

    assert result.fail == 1
    assert dl.error_index.failures(123)[0].page == 4, "重建后该能正常记录"
    print("  ✓ 记录文件损坏会自动重建")


# --------------------------------------------------------------------------
# 搜索侧：缓存 / 总页数 / 历史
# --------------------------------------------------------------------------

class FakeText:
    """替代 Client.get_text：数一下到底发了几次请求"""

    def __init__(self, html: str) -> None:
        self.html = html
        self.calls: list = []

    def __call__(self, url: str, referer: str = "", **kw) -> str:
        self.calls.append(url)
        return self.html


def search_html(ids: "list[int]", last: "int | None" = None) -> str:
    """拼一份够用的搜索页：几个画廊链接 +（可选）末页链接"""
    parts = [
        f'<a href="/g/{i}/" class="cover"><div class="caption">Title {i}</div></a>'
        for i in ids
    ]
    if last:
        parts.append(f'<a class="last" href="/search/?q=x&amp;page={last}">Last</a>')
    return "<html><body>" + "".join(parts) + "</body></html>"


def make_searcher(html: str, **kw) -> "tuple[nh.NHentai, FakeText]":
    c = nh.NHentai(**kw)
    fake = FakeText(html)
    c.client.get_text = fake
    return c, fake


def test_search_cache(tmp: Path) -> None:
    """同一页第二次要命中缓存，不再请求；关掉缓存就该真发"""
    c, fake = make_searcher(search_html([1, 2, 3]), cache_ttl=300.0)
    c.search_page("tag:english", page=2, limit=25)
    c.search_page("tag:english", page=2, limit=25)
    assert len(fake.calls) == 1, f"同一页该只请求一次，实际 {len(fake.calls)}"

    c.search_page("tag:english", page=3, limit=25)
    assert len(fake.calls) == 2, "换页当然要重新请求"

    c2, fake2 = make_searcher(search_html([1, 2, 3]), cache_ttl=0.0)
    c2.search_page("tag:english", page=1)
    c2.search_page("tag:english", page=1)
    assert len(fake2.calls) == 2, "cache_ttl=0 不该缓存"

    c.clear_cache()
    c.search_page("tag:english", page=2, limit=25)
    assert len(fake.calls) == 3, "clear_cache 之后该重新请求"
    print("  ✓ 缓存命中/失效/清空都对")


def test_total_pages(tmp: Path) -> None:
    """分页控件读得到就是真数，读不到才允许估算"""
    c, _ = make_searcher(search_html([1, 2, 3], last=7), cache_ttl=0.0)
    sp = c.search_page("x", page=2, limit=25)
    assert sp.total_pages == 7 and sp.estimated is False, sp
    assert sp.has_next is True and len(sp.items) == 3

    # 没有分页控件：一页满了才敢猜「还有下一页」
    c2, _ = make_searcher(search_html(list(range(25))), cache_ttl=0.0)
    sp2 = c2.search_page("x", page=3, limit=25)
    assert sp2.estimated is True and sp2.total_pages == 4, sp2

    c3, _ = make_searcher(search_html([1, 2, 3]), cache_ttl=0.0)
    sp3 = c3.search_page("x", page=3, limit=25)
    assert sp3.estimated is True and sp3.total_pages == 3, sp3
    assert sp3.has_next is False, "没满页就当最后一页"
    print("  ✓ 总页数：真数/估算/末页判断都对")


def test_search_history(tmp: Path) -> None:
    """历史要置顶去重、有上限、写盘能读回来"""
    path = tmp / "hist.json"
    h = nh.SearchHistory(path)
    for q in ("a", "b", "a", "c"):
        h.add(q)
    assert h.recent() == ["c", "a", "b"], h.recent()      # 后搜的在前、去重
    h2 = nh.SearchHistory(path)
    assert h2.recent() == ["c", "a", "b"], "落盘后读回来要一致"

    for i in range(50):
        h2.add(f"q{i}")
    assert len(h2.recent(100)) == nh.SearchHistory.MAX, len(h2.recent(100))
    h2.clear()
    assert h2.recent() == [] and nh.SearchHistory(path).recent() == []
    print("  ✓ 搜索历史：置顶去重 + 上限 + 落盘")


def test_corrupt_history(tmp: Path) -> None:
    """历史文件写坏了不能带崩界面"""
    path = tmp / "hist.json"
    path.write_text("{ 不是 json", encoding="utf-8")
    h = nh.SearchHistory(path)
    assert h.recent() == [], "读不出来就当没有历史"
    h.add("tag:english")
    assert h.recent() == ["tag:english"]
    print("  ✓ 历史文件损坏会自动重建")


def test_list_and_summary(tmp: Path) -> None:
    """清单输出要能给人看，也要能喂给 CLI"""
    dl, _ = make_downloader(tmp, fail_on={(0, 2), (1, 2), (2, 2), (0, 4), (1, 4), (2, 4)})
    dl.download_gallery(123)

    lines = dl.list_failures()
    text = "\n".join(lines)
    assert "2" in text and "4" in text, lines
    assert "[123]" in text, lines
    assert dl.error_index.gallery_ids() == [123]
    print("  ✓ 失败清单可读")


# --------------------------------------------------------------------------

def run_all(base: "Path | None" = None, cleanup: bool = True) -> int:
    """跑全部用例

    Args:
        base: 产物目录；None 表示用系统临时目录
        cleanup: 跑完是否删掉产物。套件里要传 False —— 本机有「单轮累计删除
                 超阈值就掐进程」的护栏，这层一次能删几十个文件，够触发。
    """
    tests = [
        test_failures_are_recorded,
        test_succeeds_on_second_server,
        test_retry_fixes_and_clears,
        test_retry_counts_attempts,
        test_corrupt_file_is_redownloaded,
        test_sibling_extension_cleanup,
        test_gallery_level_error,
        test_retry_uses_cached_media_id,
        test_corrupt_index_file,
        test_list_and_summary,
        test_search_cache,
        test_total_pages,
        test_search_history,
        test_corrupt_history,
    ]

    print("=" * 60)
    print("nhentai 离线测试（失败记录 / 重新下载 / 搜索）")
    print("=" * 60)

    root_dir = Path(base) if base else Path(tempfile.mkdtemp(prefix="_t_nherr_"))
    root_dir.mkdir(parents=True, exist_ok=True)
    print(f"产物目录: {root_dir}")

    failed = 0
    for fn in tests:
        tmp = root_dir / fn.__name__
        # 用例之间要互不影响，重跑时先把上一轮留下的文件清掉
        if tmp.exists():
            for p in sorted(tmp.rglob("*"), reverse=True):
                try:
                    p.unlink() if p.is_file() else p.rmdir()
                except OSError:
                    pass
        tmp.mkdir(parents=True, exist_ok=True)
        try:
            fn(tmp)
            print(f"✓ {fn.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"✗ {fn.__name__}: {e}")
        except Exception as e:
            failed += 1
            print(f"✗ {fn.__name__}: {type(e).__name__}: {e}")
            import traceback
            traceback.print_exc()

    if cleanup and base is None:
        shutil.rmtree(root_dir, ignore_errors=True)

    print("=" * 60)
    if failed:
        print(f"✗ {failed}/{len(tests)} 个用例失败")
        return 1
    print(f"✓ 全部通过（{len(tests)}/{len(tests)}）")
    return 0


if __name__ == "__main__":
    sys.exit(run_all())
