#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
nhentai.net 漫画下载工具（纯标准库实现）

特点
----
* 纯 Python 标准库实现，不需要 pip install 任何东西（Python 3.8+）
* 搜索本子、按 ID 或 URL 下载、断点续传
* 多线程下载、自动重试
* 可选打包成 CBZ（带 ComicInfo.xml）
* 支持 HTTP/HTTPS 代理（大陆需要代理）

nhentai 站点结构说明
-------------------
* 画廊页面：https://nhentai.net/g/{id}/
* 搜索页面：https://nhentai.net/search/?q={query}
* 图片 CDN：https://i.nhentai.net/galleries/{media_id}/{page}.{ext}
  - 图片服务器有多个：i.nhentai.net, i2.nhentai.net, i3.nhentai.net, i5.nhentai.net, i7.nhentai.net
  - media_id 从页面 JSON 数据中获取
  - 扩展名根据 type 字段：j=jpg, p=png, g=gif, w=webp

常用命令
--------
  # 搜索
  python nhentai_dl.py search "tag:english"
  
  # 按 ID 下载
  python nhentai_dl.py download 177013
  
  # 按 URL 下载
  python nhentai_dl.py download https://nhentai.net/g/177013/
  
  # 批量下载（多个 ID）
  python nhentai_dl.py download 177013 123456 789012 --proxy http://127.0.0.1:7890
  
  # 打包成 CBZ
  python nhentai_dl.py download 177013 --cbz

  # 查看失败记录
  python nhentai_dl.py retry --list -o nhentai_downloads

  # 重新下载失败页（不给 ID 就是重下所有记录里的）
  python nhentai_dl.py retry 177013 -o nhentai_downloads

失败记录
--------
失败的页会写进「输出目录/.nhentai_errors.json」，记着页码、用的 CDN 服务器、
错误原因、试过几次、最后一次尝试的时间。下一次跑 `retry` 只重下这些页，
并且自动换一台图片服务器（i / i2 / i3 / i5 / i7 轮换），修好的记录会被清掉。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

# 复用 manga18_dl 的工具函数
sys.path.insert(0, str(Path(__file__).resolve().parent))
import manga18_dl as m18

# --------------------------------------------------------------------------
# 常量
# --------------------------------------------------------------------------

BASE = "https://nhentai.net"
IMG_SERVERS = [
    "https://i.nhentai.net",
    "https://i2.nhentai.net",
    "https://i3.nhentai.net",
    "https://i5.nhentai.net",
    "https://i7.nhentai.net",
]

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# 失败记录文件（放在输出目录下，点开头，不会被打包进 CBZ）
ERROR_INDEX_NAME = ".nhentai_errors.json"

# 搜索历史（放在项目目录下，和配置文件同级）
HISTORY_NAME = "nhentai_history.json"

# 本地图片扩展名（判断「这页是不是已经下过了」时用）
IMG_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif", ".bmp"}

# 小于这个体积就当成「下到的是错误页 / 半截文件」，不算成功
MIN_IMAGE_SIZE = 1024


# --------------------------------------------------------------------------
# 数据结构
# --------------------------------------------------------------------------

@dataclass
class Gallery:
    """nhentai 画廊信息"""
    id: int
    media_id: str
    title: str
    title_en: str = ""
    title_jp: str = ""
    pages: int = 0
    tags: List[str] = None  # type: ignore
    artists: List[str] = None  # type: ignore
    languages: List[str] = None  # type: ignore
    page_types: List[str] = None  # type: ignore  # 每页的图片类型：j/p/g/w
    
    def __post_init__(self) -> None:
        if self.tags is None:
            self.tags = []
        if self.artists is None:
            self.artists = []
        if self.languages is None:
            self.languages = []
        if self.page_types is None:
            self.page_types = []


@dataclass
class DownloadResult:
    """下载结果"""
    gallery: Gallery
    ok: int = 0
    fail: int = 0
    total: int = 0
    folder: Optional[Path] = None
    cbz: Optional[Path] = None
    error: str = ""
    failed_pages: List[int] = None  # type: ignore  # 这次没下下来的页码
    repaired: int = 0               # 重试时补回来的页数

    def __post_init__(self) -> None:
        if self.failed_pages is None:
            self.failed_pages = []

    @property
    def success(self) -> bool:
        return self.error == "" and self.fail == 0 and self.ok > 0


@dataclass
class PageFailure:
    """一页的失败记录（会落盘，字段改名要考虑旧文件兼容）"""
    page: int = 0
    error: str = ""
    attempts: int = 1     # 含首次下载在内共试过几轮
    server: int = 0       # 这一轮从哪台图片服务器开始（重试时往前推）
    url: str = ""         # 最后一次尝试的地址，方便手工核对
    ext: str = ""
    first_time: float = 0.0
    last_time: float = 0.0

    def to_dict(self) -> dict:
        return {
            "page": self.page,
            "error": self.error,
            "attempts": self.attempts,
            "server": self.server,
            "url": self.url,
            "ext": self.ext,
            "first_time": self.first_time,
            "last_time": self.last_time,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "PageFailure":
        return cls(
            page=int(d.get("page", 0) or 0),
            error=str(d.get("error", "") or ""),
            attempts=int(d.get("attempts", 1) or 1),
            server=int(d.get("server", 0) or 0),
            url=str(d.get("url", "") or ""),
            ext=str(d.get("ext", "") or ""),
            first_time=float(d.get("first_time", 0.0) or 0.0),
            last_time=float(d.get("last_time", 0.0) or 0.0),
        )


@dataclass
class SearchPage:
    """一页搜索结果 + 分页信息

    总页数有两种来源：`estimated=False` 是从页面分页控件里读到的真数，
    `estimated=True` 是读不到时按「这一页有没有满」猜的（只能当"还有/没有了"用）。
    """
    items: List[dict]
    page: int = 1
    total_pages: int = 1
    estimated: bool = True

    def __post_init__(self) -> None:
        if self.items is None:
            self.items = []

    @property
    def has_next(self) -> bool:
        return self.page < max(1, self.total_pages)


@dataclass
class _PageOutcome:
    """内部用：一页下载完的结果"""
    page: int
    ok: bool
    url: str = ""
    error: str = ""


# --------------------------------------------------------------------------
# 失败记录（落盘）
# --------------------------------------------------------------------------

class ErrorIndex:
    """下载失败清单

    存在「输出目录/.nhentai_errors.json」，结构::

        {"version": 1, "updated": 时间戳, "galleries": {
            "177013": {
                "id": 177013, "title": "...", "media_id": "1234567",
                "folder": "[177013] xxx", "pages": 18,
                "page_types": ["j", "p", ...],
                "error": "",              # 非空 = 整本都没下成（加载失败等）
                "failures": [ {...PageFailure...} ]
            }
        }}

    folder 记的是相对输出目录的名字 —— 目录被移动过也能照着重试前的路径找回去，
    真找不到时再按标题重建。
    """

    VERSION = 1

    def __init__(self, path: Path, log: Optional[Callable[[str], None]] = None) -> None:
        self.path = Path(path)
        self.log = log or (lambda msg: None)
        self._data: dict = {"version": self.VERSION, "updated": 0.0, "galleries": {}}
        self.load()

    # -- 读写 ------------------------------------------------------------

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            # 记录文件坏了不能让整个下载器起不来，重建一份就是了
            self.log(f"⚠ 失败记录读不出来（{e}），将重新建立")
            return
        if isinstance(raw, dict) and isinstance(raw.get("galleries"), dict):
            self._data = raw
        else:
            self.log("⚠ 失败记录格式不对，将重新建立")

    def save(self) -> None:
        """原子写：先写 .tmp 再替换，中断也不会留下半截 JSON"""
        self._data["version"] = self.VERSION
        self._data["updated"] = time.time()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(
                json.dumps(self._data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(str(tmp), str(self.path))
        except OSError as e:
            self.log(f"⚠ 失败记录写盘失败: {e}")

    # -- 查询 ------------------------------------------------------------

    def gallery_ids(self) -> List[int]:
        out = []
        for k in self._data.get("galleries", {}):
            try:
                out.append(int(k))
            except (TypeError, ValueError):
                continue
        return sorted(out)

    def get(self, gallery_id: int) -> Optional[dict]:
        return self._data.get("galleries", {}).get(str(gallery_id))

    def failures(self, gallery_id: int) -> List[PageFailure]:
        entry = self.get(gallery_id)
        if not entry:
            return []
        return [PageFailure.from_dict(d) for d in entry.get("failures", [])]

    def has_work(self, gallery_id: Optional[int] = None) -> bool:
        ids = [gallery_id] if gallery_id is not None else self.gallery_ids()
        for gid in ids:
            e = self.get(gid)
            if not e:
                continue
            if e.get("error") or e.get("failures"):
                return True
        return False

    # -- 修改 ------------------------------------------------------------

    def set_gallery(self, gallery: Gallery, folder: Optional[Path] = None,
                    folder_name: str = "") -> None:
        """登记画廊基本信息（幂等，不会清掉已有失败记录）"""
        galaxies = self._data.setdefault("galleries", {})
        key = str(gallery.id)
        entry = galaxies.get(key)
        if not entry:
            entry = {}
            galaxies[key] = entry
        entry.update({
            "id": gallery.id,
            "title": gallery.title,
            "media_id": gallery.media_id or entry.get("media_id", ""),
            "folder": folder_name or (folder.name if folder is not None else "") or entry.get("folder", ""),
            "pages": gallery.pages or entry.get("pages", 0),
            "page_types": gallery.page_types or entry.get("page_types", []),
            "error": entry.get("error", ""),
        })
        entry.setdefault("failures", [])

    def set_gallery_error(self, gallery: Gallery, error: str,
                          folder: Optional[Path] = None) -> None:
        """整本没下成（加载失败 / 拿不到 media_id 等）"""
        self.set_gallery(gallery, folder)
        entry = self._data["galleries"][str(gallery.id)]
        entry["error"] = str(error)
        entry["failures"] = []
        self.save()

    def replace_failures(self, gallery_id: int, failures: List[PageFailure]) -> None:
        """整份替换某本的失败页；空列表 = 这本已经干净了，直接删条目"""
        galaxies = self._data.setdefault("galleries", {})
        key = str(gallery_id)
        if not failures:
            galaxies.pop(key, None)
            self.save()
            return
        entry = galaxies.setdefault(key, {})
        entry["failures"] = [f.to_dict() for f in failures]
        entry.pop("error", None)
        entry["error"] = ""
        self.save()

    def remove_pages(self, gallery_id: int, pages: List[int]) -> None:
        """清掉指定页（重试补下了）"""
        entry = self.get(gallery_id)
        if not entry:
            return
        want = set(int(p) for p in pages)
        failures = [PageFailure.from_dict(d) for d in entry.get("failures", [])]
        left = [f for f in failures if f.page not in want]
        self.replace_failures(gallery_id, left)

    def drop_gallery(self, gallery_id: int) -> None:
        self._data.get("galleries", {}).pop(str(gallery_id), None)
        self.save()

    # -- 展示 ------------------------------------------------------------

    def summary_lines(self) -> List[str]:
        """给人看的失败清单"""
        lines: List[str] = []
        for gid in self.gallery_ids():
            entry = self.get(gid) or {}
            title = entry.get("title") or f"Gallery {gid}"
            if entry.get("error"):
                lines.append(f"  [{gid}] {title} —— 整本失败: {entry['error']}")
                continue
            failures = [PageFailure.from_dict(d) for d in entry.get("failures", [])]
            if not failures:
                continue
            pages = ", ".join(str(f.page) for f in sorted(failures, key=lambda x: x.page))
            lines.append(f"  [{gid}] {title} —— {len(failures)} 页失败: {pages}")
        return lines


# --------------------------------------------------------------------------
# 工具函数
# --------------------------------------------------------------------------

def type_to_ext(t: str) -> str:
    """nhentai 的图片类型代码转扩展名"""
    return {"j": "jpg", "p": "png", "g": "gif", "w": "webp"}.get(t, "jpg")


# 常用的搜索语法（GUI 里做成快捷插入，省得每次手敲）
COMMON_QUERIES = [
    "tag:english", "tag:translated", "tag:chinese", "tag:japanese",
    "tag:full-color", "tag:doujinshi", "tag:western", "tag:yuri",
    "tag:vanilla", "tag:big-breasts", "language:english", "language:chinese",
]


class SearchHistory:
    """搜索历史（落盘，供 GUI 下拉复用）

    就一个「最近用过的词」队列，去重后置顶，最多留 30 条。
    ⚠ 写坏/读不出来都当没有历史，绝不能因此起不来界面。
    """

    MAX = 30

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path else Path(__file__).resolve().parent / HISTORY_NAME
        self._items: List[str] = []
        self.load()

    def load(self) -> None:
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    self._items = [str(x) for x in data if str(x).strip()][: self.MAX]
        except (OSError, ValueError):
            self._items = []

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(self._items, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            os.replace(str(tmp), str(self.path))
        except OSError:
            pass

    def add(self, query: str) -> None:
        q = str(query or "").strip()
        if not q:
            return
        self._items = [q] + [x for x in self._items if x != q]
        del self._items[self.MAX:]
        self.save()

    def recent(self, n: int = 20) -> List[str]:
        return list(self._items[:n])

    def clear(self) -> None:
        self._items = []
        self.save()


def _magic_ok(data: bytes) -> bool:
    """看文件头判断是不是真的图片（被拦时返回的往往是一段 HTML）"""
    if not data:
        return False
    if data[:3] == b"\xff\xd8\xff":
        return True
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return True
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return True
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return True
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return True
    return False


def extract_gallery_id(url_or_id: str) -> Optional[int]:
    """从 URL 或字符串中提取画廊 ID"""
    s = str(url_or_id).strip()
    # 直接是数字
    if s.isdigit():
        return int(s)
    # URL 格式：https://nhentai.net/g/123456/
    m = re.search(r"/g/(\d+)", s)
    if m:
        return int(m.group(1))
    return None


# --------------------------------------------------------------------------
# nhentai 客户端
# --------------------------------------------------------------------------

class NHentai:
    """nhentai.net 抓取器"""
    
    def __init__(
        self,
        client: Optional[m18.Client] = None,
        log: Optional[Callable[[str], None]] = None,
        cache_ttl: float = 300.0,
        **kw
    ) -> None:
        self.log = log or (lambda msg: None)
        self.client = client or m18.Client(log=self.log, **kw)
        # 搜索结果缓存：翻回看过的页码不再重新请求（秒数，0 = 不缓存）
        self.cache_ttl = max(0.0, float(cache_ttl or 0))
        self._cache: Dict[Tuple[str, int], Tuple[float, SearchPage]] = {}
    
    # -- 搜索 ------------------------------------------------------------
    
    def search(self, query: str, page: int = 1, limit: int = 25,
               save_html: bool = False) -> List[Dict]:
        """搜索画廊，返回结果列表（只要条目、不要分页信息时用这个）"""
        return self.search_page(query, page=page, limit=limit,
                                save_html=save_html).items
    
    def search_page(self, query: str, page: int = 1, limit: int = 25,
                    save_html: bool = False, use_cache: bool = True) -> SearchPage:
        """搜索并带上分页信息（第几页 / 共几页 / 还有没有下一页）
        
        Args:
            query: 搜索关键词，支持标签语法（如 tag:english, artist:xxx）
            page: 页码（从1开始）
            limit: 每页结果数
            save_html: 是否保存HTML用于调试
            use_cache: 是否用缓存（想强制刷新就传 False）
        """
        key = (str(query).strip(), max(1, int(page)))
        if use_cache and self.cache_ttl > 0:
            hit = self._cache.get(key)
            if hit and (time.time() - hit[0]) < self.cache_ttl:
                self.log(f"  命中缓存（{key[1]} 页，{self.cache_ttl:.0f}s 内）")
                sp = hit[1]
                return SearchPage(items=list(sp.items)[:limit], page=sp.page,
                                  total_pages=sp.total_pages, estimated=sp.estimated)
        
        sp = self._fetch_search_page(*key, limit=limit, save_html=save_html)
        if self.cache_ttl > 0:
            self._cache[key] = (time.time(), sp)
        return sp
    
    def clear_cache(self) -> None:
        self._cache.clear()
    
    def _fetch_search_page(self, query: str, page: int, limit: int = 25,
                           save_html: bool = False) -> SearchPage:
        q = urllib.parse.quote(query.strip())
        url = f"{BASE}/search/?q={q}&page={page}"
        
        self.log(f"搜索URL: {url}")
        
        try:
            html = self.client.get_text(url, referer=BASE + "/")
        except m18.SiteError as e:
            self.log(f"搜索失败: {e}")
            return SearchPage(items=[], page=page, total_pages=max(1, page), estimated=True)
        
        # 调试：保存HTML
        if save_html:
            try:
                debug_dir = Path(__file__).parent / "debug"
                debug_dir.mkdir(exist_ok=True)
                html_file = debug_dir / f"nhentai_search_{int(time.time())}.html"
                html_file.write_text(html, encoding='utf-8')
                self.log(f"已保存搜索页面到: {html_file}")
            except Exception as e:
                self.log(f"保存HTML失败: {e}")
        
        results = self._parse_results(html, url)
        total, estimated = self._parse_total_pages(html, page, len(results), limit)
        
        self.log(f"找到 {len(results)} 个结果")
        return SearchPage(items=results[:limit], page=page,
                          total_pages=total, estimated=estimated)
    
    def _parse_results(self, html: str, page_url: str) -> List[Dict]:
        """从页面 HTML 里解析结果列表（JSON 优先，没有再退回 HTML 结构）"""
        results = []
        
        # 方法1: 尝试从页面中的 JSON 数据提取
        m = re.search(r'JSON\.parse\(["\'](.+?)["\']\)', html, re.S)
        if m:
            try:
                json_str = m.group(1).encode().decode('unicode_escape')
                data = json.loads(json_str)
                if isinstance(data, dict) and 'result' in data:
                    self.log("使用JSON数据解析")
                    for item in data.get('result', []):
                        results.append(self._parse_search_item(item))
            except (json.JSONDecodeError, ValueError) as e:
                self.log(f"JSON解析失败: {e}")
        
        # 方法2: 从 HTML 解析
        if not results:
            self.log("使用HTML解析")
            results = self._parse_search_html(html, page_url)
        
        return results
    
    def _parse_total_pages(self, html: str, page: int, count: int,
                           limit: int = 25) -> Tuple[int, bool]:
        """猜总页数。

        能从分页控件里读到就是真数（`estimated=False`）；读不到时只能按「这一页
        有没有满」猜 —— 满了就先假定还有下一页，反之假定这就是最后一页。
        猜的别当精确值用，只能用来决定「下一页按钮亮不亮」。
        """
        # 分页控件上通常有个「末页」链接
        for pat in (r'class="[^"]*last[^"]*"[^>]*href="[^"]*page=(\d+)"',
                    r'href="[^"]*page=(\d+)"[^>]*class="[^"]*last[^"]*"'):
            m = re.search(pat, html, re.I)
            if m:
                return max(page, int(m.group(1))), False
        
        nums = [int(x) for x in re.findall(r'[?&]page=(\d+)', html)]
        if nums:
            return max(page, max(nums)), False
        
        return (page + 1 if count >= limit else page), True
    
    def _parse_search_item(self, item: dict) -> dict:
        """从 API 返回的项目中提取信息"""
        gallery_id = item.get('id', 0)
        media_id = item.get('media_id', '')
        title = item.get('title', {})
        
        return {
            'id': gallery_id,
            'title': title.get('english') or title.get('japanese', ''),
            'thumbnail': self._thumbnail_url(media_id, item.get('images', {}).get('cover', {}).get('t', 'j')),
            'tags': [t.get('name', '') for t in item.get('tags', [])],
            'pages': len(item.get('images', {}).get('pages', [])),
        }
    
    def _parse_search_html(self, html: str, page_url: str) -> List[Dict]:
        """从 HTML 解析搜索结果 - 改进版，使用实际的 nhentai 页面结构"""
        results = []
        
        # nhentai 的实际结构：
        # <div class="gallery">
        #   <a href="/g/123456/" class="cover">
        #     <img src="..." data-src="..." />
        #     <div class="caption">标题</div>
        #   </a>
        # </div>
        
        # 方法1: 查找所有画廊链接
        gallery_links = re.findall(r'<a[^>]+href="(/g/(\d+)/)"[^>]*class="cover"', html, re.I)
        if not gallery_links:
            # 尝试反过来的顺序
            gallery_links = re.findall(r'<a[^>]+class="cover"[^>]*href="(/g/(\d+)/)"', html, re.I)
        
        for link, gallery_id in gallery_links:
            gid = int(gallery_id)
            
            # 在链接周围查找标题和其他信息
            # 搜索包含这个ID的整个画廊块
            pattern = rf'<a[^>]+href="/g/{gallery_id}/[^>]*>(.+?)</a>'
            block_m = re.search(pattern, html, re.S | re.I)
            
            if not block_m:
                # 如果找不到完整块，至少记录ID
                results.append({
                    'id': gid,
                    'title': f"Gallery {gid}",
                    'thumbnail': "",
                    'tags': [],
                    'pages': 0,
                })
                continue
            
            block = block_m.group(1)
            
            # 提取标题 - nhentai 在 div.caption 中
            title = f"Gallery {gid}"
            title_m = re.search(r'<div[^>]+class="caption"[^>]*>([^<]+)</div>', block, re.I)
            if title_m:
                title = m18.clean_html_text(title_m.group(1))
            else:
                # 备选：直接找 div 里的文本
                div_m = re.search(r'<div[^>]*>([^<]+)</div>', block, re.I)
                if div_m:
                    title = m18.clean_html_text(div_m.group(1))
            
            # 提取缩略图
            thumbnail = ""
            img_m = re.search(r'<img[^>]+(?:data-src|src)="([^"]+)"', block, re.I)
            if img_m:
                thumbnail = img_m.group(1)
                # 确保是完整URL
                if thumbnail and not thumbnail.startswith('http'):
                    thumbnail = 'https:' + thumbnail if thumbnail.startswith('//') else BASE + thumbnail
            
            results.append({
                'id': gid,
                'title': title,
                'thumbnail': thumbnail,
                'tags': [],
                'pages': 0,
            })
        
        # 如果上述方法失败，尝试最简单的方法：找所有 /g/数字/ 格式的链接
        if not results:
            self.log("使用备用解析方法...")
            all_gallery_ids = re.findall(r'/g/(\d+)/', html)
            seen = set()
            for gid_str in all_gallery_ids:
                gid = int(gid_str)
                if gid in seen:
                    continue
                seen.add(gid)
                
                # 尝试在该ID附近找标题
                pattern = rf'/g/{gid}/[^>]*>([^<]*(?:<[^/][^>]*>[^<]*)*?)</a>'
                title_m = re.search(pattern, html, re.S)
                title = f"Gallery {gid}"
                if title_m:
                    title_text = re.sub(r'<[^>]+>', ' ', title_m.group(1))
                    title_text = m18.clean_html_text(title_text)
                    if title_text and len(title_text) > 3:
                        title = title_text
                
                results.append({
                    'id': gid,
                    'title': title,
                    'thumbnail': "",
                    'tags': [],
                    'pages': 0,
                })
        
        return results
    
    # -- 画廊信息 --------------------------------------------------------
    
    def load_gallery(self, gallery_id: int, save_html: bool = False) -> Gallery:
        """加载画廊详细信息
        
        Args:
            gallery_id: 画廊 ID
            save_html: 是否保存HTML用于调试
            
        Returns:
            Gallery 对象
        """
        url = f"{BASE}/g/{gallery_id}/"
        
        try:
            html = self.client.get_text(url, referer=BASE + "/")
        except m18.SiteError as e:
            raise m18.SiteError(f"无法加载画廊 {gallery_id}: {e}") from e
        
        # 调试：保存HTML
        if save_html:
            try:
                debug_dir = Path(__file__).parent / "debug"
                debug_dir.mkdir(exist_ok=True)
                html_file = debug_dir / f"nhentai_gallery_{gallery_id}.html"
                html_file.write_text(html, encoding='utf-8')
                self.log(f"已保存画廊页面到: {html_file}")
            except Exception as e:
                self.log(f"保存HTML失败: {e}")
        
        # 从页面提取 JSON 数据
        # nhentai 在页面中内嵌了完整的画廊数据
        
        # 方法1: 尝试多种 JSON.parse 模式
        patterns = [
            r'window\._gallery\s*=\s*JSON\.parse\("(.+?)"\s*\)',
            r'window\._gallery\s*=\s*JSON\.parse\(\'(.+?)\'\s*\)',
            r'JSON\.parse\("(.+?)"\s*\)',
            r'JSON\.parse\(\'(.+?)\'\s*\)',
        ]
        
        json_str = None
        for i, pattern in enumerate(patterns, 1):
            m = re.search(pattern, html, re.S)
            if m:
                self.log(f"  使用 JSON 模式 {i} 匹配到数据")
                json_str = m.group(1)
                break
        
        if json_str:
            try:
                # 解码 unicode 转义
                decoded = json_str.encode().decode('unicode_escape')
                data = json.loads(decoded)
                
                # 验证必要字段
                if 'id' in data and 'media_id' in data:
                    gallery = self._parse_gallery_data(data)
                    self.log(f"  ✓ 从 JSON 提取: gallery_id={gallery.id}, media_id={gallery.media_id}")
                    return gallery
                else:
                    self.log(f"  ✗ JSON 缺少必要字段（id 或 media_id）")
            except (json.JSONDecodeError, ValueError, KeyError) as e:
                self.log(f"  ✗ 解析画廊 JSON 失败: {e}")
        else:
            self.log(f"  ✗ 未找到 JSON.parse 模式")
        
        # 方法2: 尝试直接匹配 JavaScript 对象（不经过 JSON.parse）
        # 有些版本的页面可能直接使用 JavaScript 对象
        patterns_direct = [
            r'window\._gallery\s*=\s*(\{[^;]+\})\s*;',
            r'var\s+gallery\s*=\s*(\{[^;]+\})\s*;',
        ]
        
        for i, pattern in enumerate(patterns_direct, 1):
            m = re.search(pattern, html, re.S)
            if m:
                self.log(f"  使用直接对象模式 {i} 匹配到数据")
                try:
                    # 尝试解析为 JSON（可能需要一些清理）
                    obj_str = m.group(1)
                    # 移除 JavaScript 注释
                    obj_str = re.sub(r'//.*?\n', '\n', obj_str)
                    obj_str = re.sub(r'/\*.*?\*/', '', obj_str, flags=re.S)
                    data = json.loads(obj_str)
                    
                    if 'id' in data and 'media_id' in data:
                        gallery = self._parse_gallery_data(data)
                        self.log(f"  ✓ 从直接对象提取: gallery_id={gallery.id}, media_id={gallery.media_id}")
                        return gallery
                except (json.JSONDecodeError, ValueError) as e:
                    self.log(f"  ✗ 解析直接对象失败: {e}")
                    continue
        
        # 方法3: 从缩略图 URL 中推断 media_id
        # 缩略图 URL 格式: https://t.nhentai.net/galleries/{media_id}/thumb.jpg
        thumb_pattern = r'https?://[ti]\d*\.nhentai\.net/galleries/(\d+)/'
        thumb_matches = re.findall(thumb_pattern, html)
        if thumb_matches:
            # 取出现次数最多的 media_id（可能页面上有多个缩略图）
            from collections import Counter
            media_id_candidates = Counter(thumb_matches)
            media_id = media_id_candidates.most_common(1)[0][0]
            self.log(f"  ✓ 从缩略图 URL 推断: media_id={media_id}")
            
            # 从 HTML 提取其他信息
            gallery = self._parse_gallery_html(html, gallery_id)
            gallery.media_id = media_id
            return gallery
        
        # 备用方案：从 HTML 解析（media_id 为空，需要探测）
        self.log(f"  ⚠ 所有方法都失败，使用 HTML 备用解析（需要探测 media_id）")
        return self._parse_gallery_html(html, gallery_id)
    
    def _parse_gallery_data(self, data: dict) -> Gallery:
        """从 API 数据解析画廊信息"""
        images = data.get('images', {})
        pages = images.get('pages', [])
        title = data.get('title', {})
        
        # 提取标签
        tags_list = []
        artists_list = []
        languages_list = []
        
        for tag in data.get('tags', []):
            tag_type = tag.get('type', '')
            tag_name = tag.get('name', '')
            
            if tag_type == 'artist':
                artists_list.append(tag_name)
            elif tag_type == 'language':
                languages_list.append(tag_name)
            else:
                tags_list.append(tag_name)
        
        return Gallery(
            id=data.get('id', 0),
            media_id=str(data.get('media_id', '')),
            title=title.get('english') or title.get('pretty') or title.get('japanese', ''),
            title_en=title.get('english', ''),
            title_jp=title.get('japanese', ''),
            pages=len(pages),
            tags=tags_list,
            artists=artists_list,
            languages=languages_list,
            page_types=[p.get('t', 'j') for p in pages],
        )
    
    def _parse_gallery_html(self, html: str, gallery_id: int) -> Gallery:
        """从 HTML 解析画廊信息（备用方案）"""
        # 提取标题
        title = ""
        m = re.search(r'<h1[^>]*>([^<]+)</h1>', html, re.I)
        if m:
            title = m18.clean_html_text(m.group(1))
        
        if not title:
            title = f"Gallery {gallery_id}"
        
        # 提取页数
        pages = 0
        m = re.search(r'(\d+)\s*pages?', html, re.I)
        if m:
            pages = int(m.group(1))
        
        # 尝试从缩略图数量推断
        if pages == 0:
            thumb_count = len(re.findall(r'class="[^"]*thumb-container[^"]*"', html))
            if thumb_count > 0:
                pages = thumb_count
        
        return Gallery(
            id=gallery_id,
            media_id="",  # HTML 模式下无法获取，需要通过试探
            title=title,
            pages=pages,
        )
    
    # -- 图片地址 --------------------------------------------------------
    
    def _thumbnail_url(self, media_id: str, img_type: str = 'j') -> str:
        """生成缩略图 URL"""
        ext = type_to_ext(img_type)
        return f"{IMG_SERVERS[0]}/galleries/{media_id}/thumb.{ext}"
    
    def page_url(self, gallery: Gallery, page_num: int, server_idx: int = 0) -> str:
        """生成页面图片 URL
        
        Args:
            gallery: 画廊对象
            page_num: 页码（从1开始）
            server_idx: 服务器索引（0-4）
        """
        if not gallery.media_id:
            raise m18.SiteError(f"画廊 {gallery.id} 缺少 media_id，无法生成图片地址")
        
        # 获取该页的图片类型
        page_idx = page_num - 1
        if 0 <= page_idx < len(gallery.page_types):
            img_type = gallery.page_types[page_idx]
        else:
            img_type = 'j'  # 默认 jpg
        
        ext = type_to_ext(img_type)
        server = IMG_SERVERS[server_idx % len(IMG_SERVERS)]
        
        return f"{server}/galleries/{gallery.media_id}/{page_num}.{ext}"
    
    def page_urls(self, gallery: Gallery, page_num: int, start_server: int = 0,
                  count: int = 0) -> List[str]:
        """一页在所有图片服务器上的地址，从 start_server 开始轮

        重试时就靠这个换服务器：某台 CDN 偶尔会只挂掉几张图，换一台就好了。
        """
        n = count if count > 0 else len(IMG_SERVERS)
        n = min(n, len(IMG_SERVERS))
        base = int(start_server) % len(IMG_SERVERS)
        return [
            self.page_url(gallery, page_num, (base + i) % len(IMG_SERVERS))
            for i in range(n)
        ]
    
    def gallery_images(self, gallery: Gallery) -> List[str]:
        """获取画廊所有图片地址"""
        if not gallery.media_id:
            # 如果没有 media_id，尝试探测
            gallery.media_id = self._probe_media_id(gallery.id, gallery.pages)
        
        return [self.page_url(gallery, i) for i in range(1, gallery.pages + 1)]
    
    def _probe_media_id(self, gallery_id: int, pages: int) -> str:
        """探测 media_id（当从 HTML 解析时可能需要）
        
        策略：尝试常见的 media_id 格式，通过检查第一页是否存在来确认
        """
        # nhentai 的 media_id 通常是数字，且与 gallery_id 接近
        # 常见模式：gallery_id 前后偏移，或直接相同
        
        candidates = [
            str(gallery_id),
            str(gallery_id - 1),
            str(gallery_id + 1),
            str(gallery_id - 2),
            str(gallery_id + 2),
        ]
        
        for media_id in candidates:
            # 尝试访问第一页
            for ext in ['jpg', 'png', 'webp']:
                test_url = f"{IMG_SERVERS[0]}/galleries/{media_id}/1.{ext}"
                if self.client.exists(test_url, referer=f"{BASE}/g/{gallery_id}/"):
                    self.log(f"  探测到 media_id: {media_id}")
                    return media_id
        
        raise m18.SiteError(f"无法探测画廊 {gallery_id} 的 media_id")


# --------------------------------------------------------------------------
# 下载器
# --------------------------------------------------------------------------

class NHentaiDownloader:
    """nhentai 下载器"""
    
    def __init__(
        self,
        out_dir: Path,
        client: NHentai,
        jobs: int = 4,
        cbz: bool = False,
        keep_images: bool = True,
        debug: bool = False,
        log: Optional[Callable[[str], None]] = None,
        server_tries: int = 3,
        min_image_size: int = MIN_IMAGE_SIZE,
        verify_existing: bool = True,
        index_path: Optional[Path] = None,
    ) -> None:
        self.out_dir = Path(out_dir)
        self.client = client
        self.jobs = max(1, jobs)
        self.cbz = cbz
        self.keep_images = keep_images
        self.debug = debug
        self.log = log or (lambda msg: None)
        # 一页最多试几台图片服务器（多了反而拖慢整本）
        self.server_tries = max(1, min(int(server_tries), len(IMG_SERVERS)))
        self.min_image_size = max(0, int(min_image_size))
        # 断点续传时是否校验已有文件（关掉就退化成「存在且非空就算过」）
        self.verify_existing = bool(verify_existing)
        self.error_index = ErrorIndex(
            Path(index_path) if index_path else self.out_dir / ERROR_INDEX_NAME,
            log=self.log,
        )
    
    # -- 主流程 ----------------------------------------------------------
    
    def download_gallery(self, gallery_id: int) -> DownloadResult:
        """下载单个画廊"""
        self.log(f"\n{'=' * 60}")
        self.log(f"正在加载画廊信息: {gallery_id}")
        
        try:
            gallery = self.client.load_gallery(gallery_id, save_html=self.debug)
        except m18.SiteError as e:
            self.log(f"✗ 加载失败: {e}")
            # 整本没下成也记下来，否则 retry 无从下手
            self.error_index.set_gallery_error(
                Gallery(id=gallery_id, media_id="", title=f"Gallery {gallery_id}"),
                str(e),
            )
            return DownloadResult(
                gallery=Gallery(id=gallery_id, media_id="", title=f"Gallery {gallery_id}"),
                error=str(e)
            )
        
        self.log(f"标题: {gallery.title}")
        if gallery.artists:
            self.log(f"作者: {', '.join(gallery.artists)}")
        if gallery.tags:
            self.log(f"标签: {', '.join(gallery.tags[:5])}" + ("..." if len(gallery.tags) > 5 else ""))
        self.log(f"页数: {gallery.pages}")
        
        # 创建输出目录
        safe_title = m18.safe_name(f"[{gallery.id}] {gallery.title}", f"Gallery_{gallery.id}")
        folder = self.out_dir / safe_title
        folder.mkdir(parents=True, exist_ok=True)
        
        # 没有 media_id 就拼不出图片地址，先让 client 去探测
        if not gallery.media_id:
            try:
                self.client.gallery_images(gallery)
            except m18.SiteError as e:
                self.log(f"✗ 获取图片列表失败: {e}")
                self.error_index.set_gallery_error(gallery, str(e), folder)
                return DownloadResult(gallery=gallery, folder=folder, error=str(e),
                                      total=len(gallery.page_types))
        
        total = gallery.pages or len(gallery.page_types)
        if total <= 0:
            msg = "没能解析出页数"
            self.log(f"✗ {msg}")
            self.error_index.set_gallery_error(gallery, msg, folder)
            return DownloadResult(gallery=gallery, folder=folder, error=msg)
        
        result = DownloadResult(gallery=gallery, folder=folder, total=total)
        self.log(f"\n开始下载 {total} 页到: {folder}")
        
        # 断点续传：已经有完整文件的页直接跳过
        pending = []
        for idx in range(1, total + 1):
            if self._page_ready(folder, idx):
                result.ok += 1
                continue
            pending.append(idx)
        
        if result.ok:
            self.log(f"  已有 {result.ok} 页，跳过")
        
        # 多线程下载
        outcomes = self._run_pages(gallery, folder, pending,
                                   referer=f"{BASE}/g/{gallery.id}/")
        
        for o in outcomes:
            if o.ok:
                result.ok += 1
            else:
                result.fail += 1
                result.failed_pages.append(o.page)
        
        # 落盘失败记录（成功的页会顺带从旧记录里清掉）
        failures = [
            PageFailure(
                page=o.page,
                error=o.error,
                url=o.url,
                ext=gallery.page_types[o.page - 1] if 0 <= o.page - 1 < len(gallery.page_types) else "",
                attempts=1,
                server=1 % len(IMG_SERVERS),   # 下次重试从第二台开始
                first_time=time.time(),
                last_time=time.time(),
            )
            for o in outcomes if not o.ok
        ]
        self.error_index.set_gallery(gallery, folder)
        self.error_index.replace_failures(gallery.id, failures)
        
        # 打包 CBZ —— 缺页的 CBZ 看着像完整的，实际少了页，所以只在不缺页时打
        if self.cbz:
            if result.fail == 0 and result.ok > 0:
                try:
                    cbz_path = self._create_cbz(folder, gallery)
                    result.cbz = cbz_path
                    self.log(f"\n✓ 已打包: {cbz_path.name}")
                    
                    # 清理图片文件
                    if not self.keep_images:
                        for f in folder.glob("*"):
                            if f.is_file() and f.suffix.lower() in IMG_EXTS:
                                f.unlink()
                        self.log("已清理源图片")
                except Exception as e:
                    self.log(f"✗ 打包 CBZ 失败: {e}")
            else:
                self.log("\n（有缺页，跳过打包 CBZ —— 补齐后重跑会自动打包）")
        
        # 输出结果
        self.log(f"\n{'=' * 60}")
        if result.success:
            self.log(f"✓ 下载完成: {result.ok}/{result.total} 页")
        else:
            self.log(f"✗ 下载未完成: 成功 {result.ok}, 失败 {result.fail}, 共 {result.total} 页")
            if result.failed_pages:
                pages = ", ".join(str(p) for p in sorted(result.failed_pages))
                self.log(f"  失败页: {pages}")
            self.log(f"  已记入: {self.error_index.path}")
            self.log(f"  重下这些页: python nhentai_dl.py retry {gallery.id} -o {self.out_dir}")
        
        return result
    
    # -- 下载一页 --------------------------------------------------------
    
    def _run_pages(
        self,
        gallery: Gallery,
        folder: Path,
        pages: List[int],
        referer: str,
        starts: Optional[Dict[int, int]] = None,
    ) -> List[_PageOutcome]:
        """并发下载指定页，按页码排序返回每页结果"""
        if not pages:
            return []
        
        starts = starts or {}
        outcomes: List[_PageOutcome] = []
        
        with ThreadPoolExecutor(max_workers=self.jobs) as executor:
            futures = {
                executor.submit(
                    self._download_one, gallery, p, folder, referer, starts.get(p, 0)
                ): p
                for p in pages
            }
            for future in as_completed(futures):
                page = futures[future]
                try:
                    outcomes.append(future.result())
                except Exception as e:       # 线程里漏出来的异常也算这一页失败
                    self.log(f"  ✗ 第 {page} 页异常: {e}")
                    outcomes.append(_PageOutcome(page=page, ok=False, error=str(e)))
        
        outcomes.sort(key=lambda o: o.page)
        return outcomes
    
    def _download_one(
        self,
        gallery: Gallery,
        page_num: int,
        folder: Path,
        referer: str,
        start_server: int = 0,
    ) -> _PageOutcome:
        """下载单页，失败就换一台图片服务器再试"""
        urls = self.client.page_urls(gallery, page_num, start_server, self.server_tries)
        last_err = "未知错误"
        
        for i, url in enumerate(urls):
            try:
                data = self.client.client.get_bytes(url, referer=referer)
            except m18.SiteError as e:
                last_err = str(e)
                continue
            except Exception as e:
                last_err = f"{type(e).__name__}: {e}"
                continue
            
            if not _magic_ok(data):
                last_err = "返回的不是图片（多半是被拦了，换个代理试试）"
                continue
            if len(data) < self.min_image_size:
                last_err = f"图片太小（{len(data)} 字节），疑似错误页"
                continue
            
            ext = m18.sniff_image_ext(data, url)
            path = folder / f"{page_num:03d}.{ext}"
            try:
                # 清掉同一页的其他扩展名残留（URL 说 jpg、实际是 png 时会留两份）
                self._remove_siblings(folder, page_num, ext)
                path.write_bytes(data)
            except OSError as e:
                last_err = f"写入失败: {e}"
                continue
            
            self.log(f"  ✓ 第 {page_num} 页" + (f"（第 {i + 1} 台服务器）" if i else ""))
            return _PageOutcome(page=page_num, ok=True, url=url)
        
        self.log(f"  ✗ 第 {page_num} 页失败: {last_err}")
        return _PageOutcome(page=page_num, ok=False, url=urls[0], error=last_err)
    
    # -- 本地文件检查 ----------------------------------------------------
    
    def _existing_page_file(self, folder: Path, page_num: int) -> Optional[Path]:
        """找到这一页在本地的文件（不管扩展名是什么）"""
        hits = sorted(
            p for p in folder.glob(f"{page_num:03d}.*")
            if p.is_file() and p.suffix.lower() in IMG_EXTS
        )
        return hits[0] if hits else None
    
    def _page_ready(self, folder: Path, page_num: int) -> bool:
        """这一页是不是已经下好了"""
        path = self._existing_page_file(folder, page_num)
        if path is None:
            return False
        if not self.verify_existing:
            return path.stat().st_size > 0
        return self._is_complete(path)
    
    def _is_complete(self, path: Path) -> bool:
        """判断已下好的文件是不是完整的

        光看「非空」不够：下载中断留下的半截文件也是非空的，断点续传会一直跳过它，
        直到打包 CBZ 才发现少页。这里看三样 —— 体积、文件头魔数、文件尾结束标记。
        """
        try:
            size = path.stat().st_size
        except OSError:
            return False
        if size < self.min_image_size:
            return False
        
        try:
            with path.open("rb") as f:
                head = f.read(16)
                if size >= 64:
                    f.seek(-64, os.SEEK_END)
                    tail = f.read()
                else:
                    tail = head
        except OSError:
            return False
        
        if not _magic_ok(head):
            return False
        
        ext = path.suffix.lower()
        if ext in (".jpg", ".jpeg"):
            return b"\xff\xd9" in tail
        if ext == ".png":
            return b"IEND" in tail
        if ext == ".gif":
            return tail.rstrip(b"\x00").endswith(b"\x3b")
        # webp / avif 没有省事的尾标记，头对了就认
        return True
    
    def _remove_siblings(self, folder: Path, page_num: int, keep_ext: str) -> None:
        """删掉同一页的其它扩展名文件，避免目录里混着 001.jpg 和 001.png"""
        keep = "." + keep_ext.lower()
        for p in folder.glob(f"{page_num:03d}.*"):
            if p.is_file() and p.suffix.lower() in IMG_EXTS and p.suffix.lower() != keep:
                try:
                    p.unlink()
                except OSError:
                    pass
    
    # -- 重新下载 --------------------------------------------------------
    
    def list_failures(self) -> List[str]:
        """给人看的失败清单（CLI / GUI 直接打印）"""
        lines = self.error_index.summary_lines()
        return lines or ["  （没有失败记录）"]
    
    def retry_failed(
        self,
        gallery_id: Optional[int] = None,
        max_attempts: int = 0,
    ) -> Dict[int, DownloadResult]:
        """重下记录里的失败页

        Args:
            gallery_id: 只重下这一本；None 表示记录里所有的都来一遍
            max_attempts: 试过这么多次以上的页就先放一边（0 = 不限）

        Returns:
            {画廊 ID: DownloadResult}，没进索引的 ID 不会出现在结果里
        """
        index = self.error_index
        ids = [int(gallery_id)] if gallery_id is not None else index.gallery_ids()
        results: Dict[int, DownloadResult] = {}
        
        for gid in ids:
            entry = index.get(gid)
            if not entry:
                self.log(f"[ {gid} ] 没有失败记录，跳过")
                continue
            
            # 整本失败（加载不到 / 拿不到 media_id）→ 这本整体重来
            whole_book = bool(entry.get("error"))
            failures = index.failures(gid)
            if max_attempts > 0:
                skipped = [f for f in failures if f.attempts >= max_attempts]
                failures = [f for f in failures if f.attempts < max_attempts]
                for f in skipped:
                    self.log(f"  第 {f.page} 页已试 {f.attempts} 次，跳过（--max-attempts {max_attempts}）")
            if not whole_book and not failures:
                continue
            
            self.log(f"\n{'=' * 60}")
            self.log(f"重试 [{gid}] {entry.get('title') or ''}".rstrip())
            if whole_book:
                self.log(f"  上次整本失败: {entry.get('error')}")
            
            gallery = self._gallery_for_retry(gid, entry)
            if gallery is None or not gallery.media_id:
                msg = "拿不到 media_id，没法拼图片地址（可能站点暂时访问不了）"
                self.log(f"  ✗ {msg}")
                index.set_gallery_error(
                    Gallery(id=gid, media_id="", title=entry.get("title") or f"Gallery {gid}"),
                    msg,
                )
                results[gid] = DownloadResult(
                    gallery=Gallery(id=gid, media_id="", title=entry.get("title") or ""),
                    error=msg,
                )
                continue
            
            folder = self._folder_for_retry(gallery, entry)
            try:
                folder.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                msg = f"建不了目录 {folder}: {e}"
                self.log(f"  ✗ {msg}")
                results[gid] = DownloadResult(gallery=gallery, error=msg)
                continue
            
            # 整本失败就从头下，否则只补失败页
            if whole_book:
                total = gallery.pages or len(gallery.page_types)
                pages = list(range(1, total + 1))
                starts: Dict[int, int] = {}
                old_failures: List[PageFailure] = []
            else:
                pages = [f.page for f in failures]
                # 按尝试次数换服务器：第 2 次用 i2，第 3 次用 i3……
                starts = {f.page: f.server or (f.attempts % len(IMG_SERVERS)) for f in failures}
                old_failures = failures
            
            # 本地其实已经完整了的就不用再下一遍
            todo = [p for p in pages if not self._page_ready(folder, p)]
            already = len(pages) - len(todo)
            if already:
                self.log(f"  已有 {already} 页是完整的，跳过")
            if not todo:
                self.log("  ✓ 全部页都齐了，清掉记录")
                index.drop_gallery(gid)
                results[gid] = DownloadResult(gallery=gallery, folder=folder, ok=len(pages),
                                              total=len(pages))
                self._maybe_pack(gallery, folder, len(pages), 0, None)
                continue
            
            outcomes = self._run_pages(gallery, folder, todo,
                                       referer=f"{BASE}/g/{gallery.id}/", starts=starts)
            fixed = [o.page for o in outcomes if o.ok]
            broken = [o for o in outcomes if not o.ok]
            
            result = DownloadResult(gallery=gallery, folder=folder, total=len(pages))
            result.ok = len(pages) - len(broken)
            result.fail = len(broken)
            result.repaired = len(fixed)
            result.failed_pages = [o.page for o in broken]
            
            # 更新记录：补好的删掉，还失败的把次数和时间刷新
            if fixed:
                index.remove_pages(gid, fixed)
            if broken:
                err_by_page = {o.page: o for o in broken}
                kept: List[PageFailure] = []
                for f in index.failures(gid):
                    o = err_by_page.get(f.page)
                    if o is None:
                        continue
                    f.attempts += 1
                    f.server = f.attempts % len(IMG_SERVERS)
                    f.error = o.error
                    f.url = o.url
                    f.last_time = time.time()
                    kept.append(f)
                # 整本失败的情况：失败页之前没登记，现在补上
                for o in broken:
                    if not any(f.page == o.page for f in kept):
                        kept.append(PageFailure(
                            page=o.page, error=o.error, url=o.url, attempts=1,
                            server=1 % len(IMG_SERVERS),
                            first_time=time.time(), last_time=time.time(),
                        ))
                index.replace_failures(gid, kept)
            else:
                index.replace_failures(gid, [])
            
            self._maybe_pack(gallery, folder, result.ok, result.fail, result)
            
            self.log(f"\n{'=' * 60}")
            if result.fail == 0:
                self.log(f"✓ 已补齐 [{gid}]: 补回 {result.repaired} 页，共 {result.ok} 页")
            else:
                self.log(f"✗ [{gid}] 仍有 {result.fail} 页没下来: "
                         f"{', '.join(str(p) for p in sorted(result.failed_pages))}")
                self.log(f"  再试一次: python nhentai_dl.py retry {gid} -o {self.out_dir}")
            
            results[gid] = result
        
        return results
    
    def _gallery_for_retry(self, gallery_id: int, entry: dict) -> Optional[Gallery]:
        """重试用的画廊信息：先联网拿最新的，拿不到就用记录里的缓存"""
        try:
            gallery = self.client.load_gallery(gallery_id)
            if gallery.media_id:
                return gallery
            self.log("  ⚠ 重新加载没拿到 media_id，用记录里的缓存")
        except m18.SiteError as e:
            self.log(f"  ⚠ 重新加载失败（{e}），用记录里的缓存")
        except Exception as e:
            self.log(f"  ⚠ 重新加载异常（{e}），用记录里的缓存")
        
        media_id = str(entry.get("media_id") or "")
        return Gallery(
            id=gallery_id,
            media_id=media_id,
            title=entry.get("title") or f"Gallery {gallery_id}",
            pages=int(entry.get("pages") or 0),
            page_types=list(entry.get("page_types") or []),
        )
    
    def _folder_for_retry(self, gallery: Gallery, entry: dict) -> Path:
        """重试时去哪个目录：优先记录里的路径，找不到就按标题重建"""
        name = str(entry.get("folder") or "").strip()
        if name:
            candidate = self.out_dir / name
            if candidate.exists() or not any(self.out_dir.glob(f"{gallery.id}*")):
                return candidate
        return self.out_dir / m18.safe_name(
            f"[{gallery.id}] {gallery.title}", f"Gallery_{gallery.id}"
        )
    
    def _maybe_pack(self, gallery: Gallery, folder: Path, ok: int, fail: int,
                    result: Optional[DownloadResult]) -> None:
        """补齐后补一个 CBZ（只有开了 --cbz 且这次真的齐了才打）"""
        if not self.cbz or fail != 0 or ok <= 0:
            return
        try:
            cbz_path = self._create_cbz(folder, gallery)
            self.log(f"\n✓ 已打包: {cbz_path.name}")
            if result is not None:
                result.cbz = cbz_path
            if not self.keep_images:
                for f in folder.glob("*"):
                    if f.is_file() and f.suffix.lower() in IMG_EXTS:
                        f.unlink()
                self.log("已清理源图片")
        except Exception as e:
            self.log(f"✗ 打包 CBZ 失败: {e}")
    
    def _create_cbz(self, folder: Path, gallery: Gallery) -> Path:
        """创建 CBZ 文件"""
        cbz_path = folder.with_suffix(".cbz")
        
        with zipfile.ZipFile(cbz_path, "w", zipfile.ZIP_DEFLATED) as zf:
            # 添加图片
            for img in sorted(folder.glob("*")):
                if img.is_file() and img.suffix.lower() in [".jpg", ".jpeg", ".png", ".gif", ".webp"]:
                    zf.write(img, img.name)
            
            # 添加 ComicInfo.xml
            xml = self._comic_info_xml(gallery)
            zf.writestr("ComicInfo.xml", xml)
        
        return cbz_path
    
    def _comic_info_xml(self, gallery: Gallery) -> str:
        """生成 ComicInfo.xml"""
        def esc(s: str) -> str:
            return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        
        xml = '<?xml version="1.0" encoding="utf-8"?>\n'
        xml += '<ComicInfo xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
        xml += 'xmlns:xsd="http://www.w3.org/2001/XMLSchema">\n'
        xml += f"  <Title>{esc(gallery.title)}</Title>\n"
        
        if gallery.artists:
            xml += f"  <Writer>{esc(', '.join(gallery.artists))}</Writer>\n"
        
        xml += f"  <PageCount>{gallery.pages}</PageCount>\n"
        
        if gallery.tags:
            xml += f"  <Tags>{esc(', '.join(gallery.tags))}</Tags>\n"
        
        if gallery.languages:
            xml += f"  <LanguageISO>{esc(gallery.languages[0])}</LanguageISO>\n"
        
        xml += f"  <Web>{BASE}/g/{gallery.id}/</Web>\n"
        xml += "</ComicInfo>\n"
        
        return xml


# --------------------------------------------------------------------------
# 命令行接口
# --------------------------------------------------------------------------

def cmd_search(args) -> int:
    """搜索命令"""
    client = NHentai(
        proxy=args.proxy,
        cookie=args.cookie,
        timeout=args.timeout,
        cache_ttl=0.0 if getattr(args, "no_cache", False) else 300.0,
        log=print,
    )
    
    # 只看历史，不动网络
    if getattr(args, "history", False):
        hist = SearchHistory()
        items = hist.recent(50)
        if not items:
            print("还没有搜索历史")
            return 0
        print(f"搜索历史（{len(items)} 条）:")
        for i, q in enumerate(items, 1):
            print(f"  {i}. {q}")
        return 0
    
    page = args.page if hasattr(args, 'page') else 1
    
    print(f"\n搜索: {args.query}")
    if page > 1:
        print(f"页码: {page}")
    print()
    
    sp = client.search_page(args.query, page=page, limit=args.limit)
    results = sp.items
    
    if not results:
        print("未找到结果")
        if page > 1:
            print("提示：可能已经超过最后一页，请尝试较小的页码")
        return 0
    
    total = sp.total_pages
    print(f"找到 {len(results)} 个结果"
          f"（第 {page} / {'约 ' if sp.estimated else ''}{total} 页）：\n")
    for i, item in enumerate(results, 1 + (page - 1) * args.limit):
        print(f"{i}. [{item['id']}] {item['title']}")
        if item.get('pages'):
            print(f"   {item['pages']} 页")
        if item.get('tags'):
            print(f"   标签: {', '.join(item['tags'][:3])}" + ("..." if len(item['tags']) > 3 else ""))
        print(f"   URL: {BASE}/g/{item['id']}/")
        print()
    
    # 提示下一页：有真数就按真数，只有估算时按「这一页满了没」
    if sp.has_next or (sp.estimated and len(results) >= args.limit):
        print(f"提示：使用 --page {page + 1} 查看下一页")
        print(f"      python nhentai_dl.py search \"{args.query}\" --page {page + 1}")
    else:
        print(f"已经是最后一页了（共 {total} 页）" if not sp.estimated
              else "这一页没满，多半已经是最后一页了")
    
    SearchHistory().add(args.query)
    return 0


def _build_client_and_downloader(args, log) -> "NHentaiDownloader":
    client = NHentai(
        proxy=args.proxy,
        cookie=args.cookie,
        timeout=args.timeout,
        log=log,
    )
    return NHentaiDownloader(
        out_dir=args.out_dir,
        client=client,
        jobs=args.jobs,
        cbz=args.cbz,
        keep_images=args.keep_images,
        debug=args.debug,
        log=log,
    )


def cmd_download(args) -> int:
    """下载命令"""
    log = print if not args.quiet else (lambda x: None)
    downloader = _build_client_and_downloader(args, log)
    
    # 提取所有画廊 ID
    gallery_ids = []
    for item in args.galleries:
        gid = extract_gallery_id(item)
        if gid:
            gallery_ids.append(gid)
        else:
            print(f"✗ 无法识别的画廊 ID 或 URL: {item}")
    
    if not gallery_ids:
        print("✗ 没有有效的画廊 ID")
        return 1
    
    # 下载
    success_count = 0
    failed_ids: List[int] = []
    for gid in gallery_ids:
        result = downloader.download_gallery(gid)
        if result.success:
            success_count += 1
        else:
            failed_ids.append(gid)
    
    print(f"\n{'=' * 60}")
    print(f"总计: {success_count}/{len(gallery_ids)} 个画廊下载成功")
    
    if failed_ids:
        ids = " ".join(str(i) for i in failed_ids)
        print(f"\n有 {len(failed_ids)} 本没下完，失败记录已写入 {downloader.error_index.path}")
        for line in downloader.list_failures():
            print(line)
        print(f"\n重下这些页:")
        print(f"  python nhentai_dl.py retry {ids} -o {args.out_dir}")
        if args.proxy:
            print(f"（别忘了 --proxy {args.proxy}）")
    
    return 0 if success_count == len(gallery_ids) else 1


def cmd_retry(args) -> int:
    """重新下载失败页"""
    log = print if not args.quiet else (lambda x: None)
    downloader = _build_client_and_downloader(args, log)
    
    # 只列清单，不动网络
    if args.list:
        print(f"\n失败记录: {downloader.error_index.path}")
        for line in downloader.list_failures():
            print(line)
        return 0
    
    gallery_ids = []
    for item in args.galleries or []:
        gid = extract_gallery_id(item)
        if gid:
            gallery_ids.append(gid)
        else:
            print(f"✗ 无法识别的画廊 ID 或 URL: {item}")
    
    # 一个都不给 = 把记录里所有的都重下一遍
    if not gallery_ids:
        gallery_ids = downloader.error_index.gallery_ids()
        if not gallery_ids:
            print("没有失败记录，不用重试")
            return 0
    elif args.galleries and not gallery_ids:
        print("✗ 没有有效的画廊 ID")
        return 1
    
    print(f"\n准备重试 {len(gallery_ids)} 本")
    if args.max_attempts > 0:
        print(f"（试过 {args.max_attempts} 次以上的页会跳过）")
    
    results = {}
    for gid in gallery_ids:
        results.update(downloader.retry_failed(gid, max_attempts=args.max_attempts))
    
    fixed = [gid for gid, r in results.items() if r.fail == 0 and r.error == ""]
    print(f"\n{'=' * 60}")
    print(f"重试结果: {len(fixed)}/{len(results)} 本已补齐")
    
    left = downloader.error_index.summary_lines()
    if left:
        print("\n还剩这些没下来:")
        for line in left:
            print(line)
        return 1
    
    print("✓ 失败记录已清空")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="nhentai.net 漫画下载工具",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    
    # 全局参数
    parser.add_argument("--proxy", default="", help="HTTP 代理，如 http://127.0.0.1:7890")
    parser.add_argument("--cookie", default="", help="Cookie（如需登录）")
    parser.add_argument("--timeout", type=float, default=30.0, help="请求超时（秒）")
    parser.add_argument("-q", "--quiet", action="store_true", help="静默模式")
    
    subparsers = parser.add_subparsers(dest="command", help="子命令")
    
    # search 命令
    search_parser = subparsers.add_parser("search", help="搜索画廊")
    search_parser.add_argument("query", help="搜索关键词（支持标签语法：tag:english）")
    search_parser.add_argument("--page", type=int, default=1, help="页码（从1开始，默认1）")
    search_parser.add_argument("--limit", type=int, default=25, help="每页结果数量（默认25）")
    search_parser.add_argument("--no-cache", action="store_true",
                              help="跳过搜索结果缓存（默认 5 分钟内同一页不重复请求）")
    search_parser.add_argument("--history", action="store_true",
                              help="只列出搜索历史，不联网")
    
    # download 命令
    dl_parser = subparsers.add_parser("download", help="下载画廊")
    dl_parser.add_argument("galleries", nargs="+", help="画廊 ID 或 URL（可多个）")
    dl_parser.add_argument("-o", "--out-dir", type=Path, default=Path("nhentai_downloads"),
                          help="输出目录")
    dl_parser.add_argument("-j", "--jobs", type=int, default=4, help="并发下载数")
    dl_parser.add_argument("--cbz", action="store_true", help="打包成 CBZ")
    dl_parser.add_argument("--no-keep-images", dest="keep_images", action="store_false",
                          help="打包后删除源图片")
    dl_parser.add_argument("--debug", action="store_true", help="保存HTML用于调试")
    
    # retry 命令（重下失败页）
    rt_parser = subparsers.add_parser(
        "retry",
        help="重新下载之前失败的页",
        description="读取 输出目录/.nhentai_errors.json，只重下记录里失败的页，并自动换一台图片服务器。",
    )
    rt_parser.add_argument("galleries", nargs="*", help="画廊 ID 或 URL；留空 = 重下记录里所有")
    rt_parser.add_argument("-o", "--out-dir", type=Path, default=Path("nhentai_downloads"),
                          help="输出目录（要和下载时用的同一个）")
    rt_parser.add_argument("-j", "--jobs", type=int, default=4, help="并发下载数")
    rt_parser.add_argument("--cbz", action="store_true", help="补齐后打包成 CBZ")
    rt_parser.add_argument("--no-keep-images", dest="keep_images", action="store_false",
                          help="打包后删除源图片")
    rt_parser.add_argument("--debug", action="store_true", help="保存HTML用于调试")
    rt_parser.add_argument("--list", action="store_true", help="只列出失败记录，不下载")
    rt_parser.add_argument("--max-attempts", type=int, default=0,
                          help="试过这么多次以上的页先跳过（0=不限，默认0）")
    
    args = parser.parse_args()
    
    if not args.command:
        parser.print_help()
        return 0
    
    try:
        if args.command == "search":
            return cmd_search(args)
        elif args.command == "download":
            return cmd_download(args)
        elif args.command == "retry":
            return cmd_retry(args)
    except KeyboardInterrupt:
        print("\n\n用户中断")
        return 130
    except Exception as e:
        print(f"\n✗ 错误: {e}")
        if not args.quiet:
            import traceback
            traceback.print_exc()
        return 1
    
    return 0


if __name__ == "__main__":
    sys.exit(main())
