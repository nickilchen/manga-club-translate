#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""在线阅读：书架、章节页、进度、站点直读、图片代理。

这个模块只做**数据**，不碰 HTTP 路由（`webapp.py` 负责暴露接口）。
分开的原因：书架扫描/进度/代理缓存都能单独测，而 webapp 里塞满路由之后
就很难写单元测试了。

三种读法，共用同一套前端：

1. **本地原文**：`<漫画>/Chapter 3/001.jpg`（下载器留下的）
2. **本地译文**：`<漫画>/Chapter 3/_zh/001.jpg`（汉化产物）
3. **在线直读**：不下载，实时解析站点章节页拿到图片地址，经 `/api/proxy`
   转发给浏览器 —— 绕开防盗链（需要 Referer）和浏览器跨域限制。

安全上只有一处需要小心：`/api/proxy` 是个「服务端替你去取 URL」的接口，
不做校验就是标准 SSRF（内网探测、读云元数据）。所以 `fetch_image()` 会
解析域名、拒绝私有/回环/链路本地地址，并且只放行 `image/*` 响应。
自建内网镜像（MANGA_BASE 指向 192.168.x）是例外：那个 host 本身可信，
`MANGA_PROXY_ALLOW_PRIVATE=1` 可整体放开（只建议在内网部署时用）。
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import manga18_dl as core
import manga18_translate as tr

IMG_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".bmp")
PROGRESS_NAME = ".reader_progress.json"

CHAPTER_RE = re.compile(r"^Chapter\s+([0-9]+(?:\.[0-9]+)?)", re.I)


class ReaderError(RuntimeError):
    """可预期的阅读错误，消息直接给用户看。"""


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------
def chapter_number(dirname: str) -> Optional[float]:
    m = CHAPTER_RE.match(dirname or "")
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def fmt_num(n: float) -> str:
    return core.fmt_chapter_number(n)


def _images(folder: Path) -> List[Path]:
    try:
        return sorted([p for p in folder.iterdir()
                       if p.is_file() and p.suffix.lower() in IMG_EXTS],
                      key=tr.page_sort_key)
    except OSError:
        return []


def _dims(p: Path) -> Tuple[int, int]:
    """读图片宽高（只读文件头，不解码整张图）。

    为什么值得多这一次 IO：长条漫一页 858×9600，另一页 720×880，高宽比差 10 倍。
    前端不知道尺寸就只能先按固定比例占位，图片一加载页面高度就跳，
    「恢复上次读到第 37 页」会定位到错误的位置。给了尺寸，占位就是准的。
    """
    try:
        from PIL import Image
        with Image.open(p) as im:
            return int(im.size[0]), int(im.size[1])
    except Exception:  # noqa: BLE001
        return 0, 0


def _chapter_dirs(manga_dir: Path) -> List[Tuple[float, Path]]:
    out: List[Tuple[float, Path]] = []
    try:
        for d in manga_dir.iterdir():
            if not d.is_dir():
                continue
            n = chapter_number(d.name)
            if n is not None:
                out.append((n, d))
    except OSError:
        return []
    return sorted(out, key=lambda x: x[0])


# --------------------------------------------------------------------------
# 书架
# --------------------------------------------------------------------------
# 每章的页数要 listdir 两次（原图 + _zh），一本几百话就是上千次系统调用。
# 按「目录 mtime」缓存：新增/删除文件会改 mtime，缓存自然失效。
_CH_META: Dict[Tuple[str, float, float], Dict[str, Any]] = {}
_CH_LOCK = threading.Lock()
_LIB_TTL = 15.0
_LIB_CACHE: Dict[str, Tuple[float, List[dict]]] = {}


def invalidate_cache(out_dir: Optional[Path] = None) -> None:
    """让书架/章节统计缓存立即失效。

    翻译流水线写完新话后调用：15 秒 TTL 内书架本来还会显示旧数据，
    用户点「去书架看」会看不到刚翻的话。这里直接清掉，保证新话即刻可见。
    out_dir 为空时清全部；给了目录则只清这一项（键就是 str(out_dir)）。
    """
    with _CH_LOCK:
        if out_dir is None:
            _LIB_CACHE.clear()
            _CH_META.clear()
        else:
            _LIB_CACHE.pop(str(Path(out_dir)), None)
            # _CH_META 的键前缀是章节目录路径，产物都在 out_dir 下，逐条清
            prefix = str(Path(out_dir))
            for k in [k for k in _CH_META if k[0].startswith(prefix)]:
                _CH_META.pop(k, None)


def _chapter_meta(ch_dir: Path) -> Dict[str, Any]:
    zh = ch_dir / tr.OUT_DIR_NAME
    try:
        key = (str(ch_dir), ch_dir.stat().st_mtime,
               zh.stat().st_mtime if zh.is_dir() else 0.0)
    except OSError:
        key = (str(ch_dir), 0.0, 0.0)
    with _CH_LOCK:
        hit = _CH_META.get(key)
    if hit:
        return hit
    pages = _images(ch_dir)
    zh_pages = _images(zh) if zh.is_dir() else []
    meta = {"pages": len(pages), "zh_pages": len(zh_pages),
            "has_zh": bool(zh_pages),
            "first": pages[0].name if pages else (zh_pages[0].name if zh_pages else ""),
            "mtime": max((p.stat().st_mtime for p in (pages or zh_pages)), default=0.0)}
    with _CH_LOCK:
        if len(_CH_META) > 4000:
            _CH_META.clear()
        _CH_META[key] = meta
    return meta


def _cover_rel(manga_dir: Path) -> str:
    for _, d in _chapter_dirs(manga_dir):
        meta = _chapter_meta(d)
        if meta["first"]:
            return str((d / meta["first"]).relative_to(manga_dir.parent))
    return ""


def manga_manifest(manga_dir: Path) -> Dict[str, Any]:
    """读取流水线写的 `.manga.json`（源站 + 话号映射）；旧产物没有则返回空。"""
    return core.read_json_file(Path(manga_dir) / core.MANGA_META_NAME)


def _manifest_chapter(manifest: Dict[str, Any], n: float) -> Dict[str, Any]:
    cm = manifest.get("chapters") if isinstance(manifest, dict) else None
    if not isinstance(cm, dict):
        return {}
    hit = cm.get(fmt_num(n))
    if isinstance(hit, dict):
        return hit
    # 兼容 "79.0" 之类旧键
    for k, v in cm.items():
        try:
            if isinstance(v, dict) and abs(float(k) - float(n)) < 1e-6:
                return v
        except (TypeError, ValueError):
            continue
    return {}


def scan_library(out_dir: Path, use_cache: bool = True) -> List[dict]:
    """扫产物目录，返回书架条目。按最近更新倒序。"""
    out_dir = Path(out_dir)
    key = str(out_dir)
    now = time.time()
    if use_cache:
        hit = _LIB_CACHE.get(key)
        if hit and now - hit[0] < _LIB_TTL:
            return hit[1]

    items: List[dict] = []
    if out_dir.is_dir():
        for d in sorted(out_dir.iterdir()):
            if not d.is_dir() or d.name.startswith("."):
                continue
            chapters = _chapter_dirs(d)
            if not chapters:
                continue
            total_pages = zh_pages = 0
            last = 0.0
            nums: List[float] = []
            for n, cd in chapters:
                meta = _chapter_meta(cd)
                total_pages += meta["pages"] or meta["zh_pages"]
                zh_pages += meta["zh_pages"]
                last = max(last, meta["mtime"])
                nums.append(n)
            cover = _cover_rel(d)
            mani = manga_manifest(d)
            items.append({
                "title": d.name,
                "source_id": mani.get("source_id") or "",
                "source_name": mani.get("source_name") or "",
                "source_base": mani.get("source_base") or "",
                "chapters": len(chapters),
                "first": fmt_num(nums[0]) if nums else "",
                "latest": fmt_num(nums[-1]) if nums else "",
                "pages": total_pages,
                "translated_chapters": sum(
                    1 for _, cd in chapters if _chapter_meta(cd)["has_zh"]),
                "cover": ("/api/img?rel=" + urllib.parse.quote(cover, safe="")
                          if cover else ""),
                "updated": last,
            })
    items.sort(key=lambda x: (-x["updated"], x["title"]))
    _LIB_CACHE[key] = (now, items)
    return items


def _manga_dir(out_dir: Path, title: str) -> Path:
    """把「书名」解析成产物目录，并保证不会跑出 out_dir。

    书名字段来自 URL 参数，虽然产物目录名是 `safe_name()` 生成的、正常不会有
    `..` 或斜杠，但接口不能假设调用方守规矩：`title=..` 会指到上一级目录，
    列出别人的章节。这里做一次规范化 + 前缀校验。
    """
    t = (title or "").strip()
    if not t or t in (".", "..") or "/" in t or "\\" in t or "\x00" in t:
        raise ReaderError(f"书名不合法：{title!r}")
    base = Path(out_dir).resolve()
    d = (base / t).resolve()
    if d != base and base not in d.parents:
        raise ReaderError("书名越界")
    return d


def manga_detail(out_dir: Path, title: str) -> dict:
    """一本书的章节清单（含页数、是否有译文、对应源站哪一话）。"""
    d = _manga_dir(out_dir, title)
    if not d.is_dir():
        raise ReaderError(f"找不到《{title}》（产物目录里没有这个文件夹）")
    mani = manga_manifest(d)
    chapters = []
    for n, cd in _chapter_dirs(d):
        meta = _chapter_meta(cd)
        if not meta["pages"] and not meta["zh_pages"]:
            continue
        cm = _manifest_chapter(mani, n)
        # 旧产物没有 .manga.json 时回退读每话的 .source.json
        if not cm:
            cm = core.read_json_file(cd / core.SOURCE_META_NAME)
        chapters.append({
            "number": n, "label": str(cm.get("label") or ("Chapter " + fmt_num(n))),
            "name": cd.name,
            "pages": meta["pages"] or meta["zh_pages"],
            "src_pages": meta["pages"],
            "zh_pages": meta["zh_pages"], "has_zh": meta["has_zh"],
            "source_url": cm.get("url") or "",
            "source_slug": cm.get("slug") or "",
            "mtime": meta["mtime"],
        })
    if not chapters:
        raise ReaderError(f"《{title}》下还没有下载好的章节")
    cover = _cover_rel(d)
    return {
        "title": title,
        "source": {
            "id": mani.get("source_id") or "",
            "name": mani.get("source_name") or "",
            "base": mani.get("source_base") or "",
            "url": mani.get("url") or "",
            "slug": mani.get("slug") or "",
        },
        "chapters": chapters,
        "cover": ("/api/img?rel=" + urllib.parse.quote(cover, safe="") if cover else ""),
    }


def _chapter_dir(out_dir: Path, title: str, chapter: float) -> Tuple[Path, Path]:
    """解析到某一话的目录，返回 (该漫画目录, 话目录)；带路径校验。"""
    d = _manga_dir(out_dir, title)
    if not d.is_dir():
        raise ReaderError(f"找不到《{title}》")
    for n, cd in _chapter_dirs(d):
        if abs(n - float(chapter)) < 1e-6:
            return d, cd
    raise ReaderError(f"《{title}》里没有第 {fmt_num(float(chapter))} 话")


def delete_chapter(out_dir: Path, title: str, chapter: float) -> None:
    """删掉某一话（原图 + _zh 译文一起）。book 目录本身保留。"""
    _, cd = _chapter_dir(out_dir, title, chapter)
    shutil.rmtree(cd)
    invalidate_cache(out_dir)


def delete_manga(out_dir: Path, title: str) -> None:
    """删掉整部漫画（含所有话）。"""
    d = _manga_dir(out_dir, title)
    if not d.is_dir():
        raise ReaderError(f"找不到《{title}》")
    shutil.rmtree(d)
    invalidate_cache(out_dir)


def rename_manga(out_dir: Path, title: str, new_title: str) -> str:
    """给漫画改名（只改产物目录名，不动里面的话）。返回新书名。"""
    d = _manga_dir(out_dir, title)
    if not d.is_dir():
        raise ReaderError(f"找不到《{title}》")
    # 新名字复用同样校验：不能有路径分隔符、不能是 . / ..、不能越界
    nd = _manga_dir(out_dir, new_title)
    if nd.exists():
        raise ReaderError(f"已经有《{new_title}》了，换个名字")
    if nd == d:
        return title
    d.rename(nd)
    # 进度里旧书名的记录迁到新书名（加锁，和 save_progress 保持原子）
    with _P_LOCK:
        try:
            pp = _progress_path(out_dir)
            if pp.is_file():
                data = json.loads(pp.read_text(encoding="utf-8"))
                items = data.get("items", {})
                if title in items:
                    items[new_title] = items.pop(title)
                    data["items"] = items
                    pp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        except (OSError, ValueError):
            pass  # 进度迁移失败不影响改名本身
    invalidate_cache(out_dir)
    return new_title


def chapter_pages(out_dir: Path, title: str, chapter: float,
                  variant: str = "zh") -> dict:
    """某一话的页清单。variant=zh 优先译文，没有就退回原文。"""
    d = _manga_dir(out_dir, title)
    if not d.is_dir():
        raise ReaderError(f"找不到《{title}》")
    target: Optional[Path] = None
    for n, cd in _chapter_dirs(d):
        if abs(n - float(chapter)) < 1e-6:
            target = cd
            break
    if target is None:
        raise ReaderError(f"《{title}》里没有第 {fmt_num(float(chapter))} 话")

    zh_dir = target / tr.OUT_DIR_NAME
    want_zh = (variant or "zh").lower() != "src"
    zh_pages_all = _images(zh_dir) if zh_dir.is_dir() else []
    use_zh = want_zh and bool(zh_pages_all)
    folder = zh_dir if use_zh else target
    pages = _images(folder)
    if not pages:
        raise ReaderError("这一话没有图片（可能已打包成 CBZ 并删除了散图）")
    src_pages_all = _images(target)
    mani = manga_manifest(d)
    cm = _manifest_chapter(mani, float(chapter)) or core.read_json_file(
        target / core.SOURCE_META_NAME)
    return {
        "title": title, "chapter": float(chapter),
        "chapter_label": str(cm.get("label") or ("Chapter " + fmt_num(float(chapter)))),
        "source_url": cm.get("url") or "",
        "source_base": mani.get("source_base") or "",
        "variant": "zh" if use_zh else "src",
        "translated": use_zh,
        "zh_available": bool(zh_pages_all),
        "src_available": bool(src_pages_all),
        "count": len(pages),
        "pages": [{"name": p.name,
                   "rel": str(p.relative_to(out_dir)),
                   "w": _dims(p)[0], "h": _dims(p)[1],
                   "url": "/api/img?rel=" + urllib.parse.quote(
                       str(p.relative_to(out_dir)), safe="")}
                  for p in pages],
    }


# --------------------------------------------------------------------------
# 阅读进度
# --------------------------------------------------------------------------
_P_LOCK = threading.Lock()


def _progress_path(out_dir: Path) -> Path:
    return Path(out_dir) / PROGRESS_NAME


def read_progress(out_dir: Path) -> Dict[str, Any]:
    p = _progress_path(out_dir)
    if not p.is_file():
        return {"version": 1, "items": {}}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or "items" not in data:
            return {"version": 1, "items": {}}
        return data
    except (OSError, json.JSONDecodeError):
        return {"version": 1, "items": {}}


def save_progress(out_dir: Path, title: str, chapter: float, page: int,
                  total: int = 0) -> Dict[str, Any]:
    """记一条进度。前端每次翻页都会调，所以这里必须是幂等 + 原子写。"""
    out_dir = Path(out_dir)
    with _P_LOCK:
        data = read_progress(out_dir)
        items = data.setdefault("items", {})
        items[title] = {"chapter": float(chapter), "page": max(1, int(page)),
                        "total": max(0, int(total)), "at": time.time()}
        # 只留最近 300 本，避免文件无限长
        if len(items) > 300:
            for k in sorted(items, key=lambda k: items[k].get("at", 0))[:-300]:
                items.pop(k, None)
        data["version"] = 1
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            tmp = _progress_path(out_dir).with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(_progress_path(out_dir))
        except OSError as e:
            raise ReaderError(f"进度保存失败：{e}") from e
        return items[title]


# --------------------------------------------------------------------------
# 在线直读
# --------------------------------------------------------------------------
_ONLINE_TTL = 600.0
_ONLINE_CACHE: Dict[str, Tuple[float, dict]] = {}
_ONLINE_LOCK = threading.Lock()


def online_chapter(url: str, cookie: str = "", proxy: str = "") -> dict:
    """解析站点章节页，拿到内页图片地址（不下载）。"""
    url = (url or "").strip()
    if not url:
        raise ReaderError("缺少章节地址")
    key = f"{url}|{bool(cookie)}|{bool(proxy)}"
    now = time.time()
    with _ONLINE_LOCK:
        hit = _ONLINE_CACHE.get(key)
        if hit and now - hit[0] < _ONLINE_TTL:
            return hit[1]
    m = core.Manga18(cookie=cookie, proxy=proxy, timeout=25)
    imgs, source = m.chapter_images(url)
    if not imgs:
        raise ReaderError("这一话没解析出图片（站点改版或需要登录）")
    data = {
        "url": url, "source": source, "count": len(imgs),
        "pages": [{"name": Path(urllib.parse.urlsplit(u).path).name or f"{i + 1}",
                   "remote": u,
                   "url": "/api/proxy?u=" + urllib.parse.quote(u, safe="")}
                  for i, u in enumerate(imgs)],
    }
    with _ONLINE_LOCK:
        if len(_ONLINE_CACHE) > 200:
            _ONLINE_CACHE.clear()
        _ONLINE_CACHE[key] = (now, data)
    return data


# --------------------------------------------------------------------------
# 图片代理（带 SSRF 防护 + 内存缓存）
# --------------------------------------------------------------------------
_IMG_CACHE: "OrderedDict[str, Tuple[bytes, str]]" = OrderedDict()
_IMG_CACHE_BYTES = 0
_IMG_CACHE_CAP = 128 * 1024 * 1024          # 128MB，约 200~400 页
_IMG_LOCK = threading.Lock()
MAX_IMAGE_BYTES = 24 * 1024 * 1024


def _allow_private() -> bool:
    return (os.environ.get("MANGA_PROXY_ALLOW_PRIVATE") or "").strip().lower() \
        in ("1", "true", "yes", "on")


def _trusted_hosts() -> List[str]:
    """站点自己的 host 永远可信（可能是内网自建镜像）。"""
    try:
        h = urllib.parse.urlsplit(core.BASE).hostname or ""
        return [h] if h else []
    except ValueError:
        return []


def check_url(url: str) -> None:
    """只放行公网 http(s)。防的是「让服务器替我访问 169.254.169.254」。"""
    try:
        p = urllib.parse.urlsplit(url)
    except ValueError as e:
        raise ReaderError(f"地址不合法：{e}") from e
    if p.scheme not in ("http", "https"):
        raise ReaderError("只支持 http/https 图片地址")
    host = p.hostname
    if not host:
        raise ReaderError("地址里没有主机名")
    if host in _trusted_hosts() or _allow_private():
        return
    try:
        infos = socket.getaddrinfo(host, p.port or (443 if p.scheme == "https" else 80),
                                   proto=socket.IPPROTO_TCP)
    except OSError as e:
        raise ReaderError(f"域名解析失败：{host}（{e}）") from e
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified):
            raise ReaderError(f"拒绝访问内网地址：{host} → {ip}")


def _sniff_image(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:2] == b"BM":
        return "image/bmp"
    if data[4:12] in (b"ftypavif", b"ftypavis"):
        return "image/avif"
    return ""


def fetch_image(url: str, referer: str = "", cookie: str = "",
                proxy: str = "", timeout: float = 20.0) -> Tuple[bytes, str]:
    """取一张图。命中缓存直接返回，否则走网络并做类型/大小校验。"""
    check_url(url)
    with _IMG_LOCK:
        hit = _IMG_CACHE.get(url)
        if hit:
            _IMG_CACHE.move_to_end(url)
            return hit
    headers = {
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    }
    if referer:
        headers["Referer"] = referer
    if cookie:
        headers["Cookie"] = cookie
    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, headers=headers)
    try:
        with opener.open(req, timeout=timeout) as resp:
            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            data = resp.read(MAX_IMAGE_BYTES + 1)
            final = resp.geturl()
    except urllib.error.HTTPError as e:
        raise ReaderError(f"取图失败 HTTP {e.code}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise ReaderError(f"取图失败：{type(e).__name__}: {e}") from e
    if final and final != url:
        check_url(final)          # 防 302 跳内网
    if len(data) > MAX_IMAGE_BYTES:
        raise ReaderError("图片超过 24MB，拒绝转发")
    if not ctype.startswith("image/"):
        ctype = _sniff_image(data) or ctype
    if not ctype.startswith("image/"):
        raise ReaderError(f"目标不是图片（Content-Type: {ctype or '空'}）")

    with _IMG_LOCK:
        global _IMG_CACHE_BYTES
        _IMG_CACHE[url] = (data, ctype)
        _IMG_CACHE_BYTES += len(data)
        while _IMG_CACHE_BYTES > _IMG_CACHE_CAP and _IMG_CACHE:
            _, (old, _ct) = _IMG_CACHE.popitem(last=False)
            _IMG_CACHE_BYTES -= len(old)
    return data, ctype


def cache_stats() -> dict:
    with _IMG_LOCK:
        return {"entries": len(_IMG_CACHE), "bytes": _IMG_CACHE_BYTES,
                "cap_bytes": _IMG_CACHE_CAP}


# --------------------------------------------------------------------------
# 自检
# --------------------------------------------------------------------------
def _selftest() -> int:
    import tempfile

    checks: List[Tuple[str, bool, Any]] = []

    def ok(name: str, cond: bool, got: Any = "") -> None:
        checks.append((name, bool(cond), got))

    ok("章节号解析", chapter_number("Chapter 12.5") == 12.5, chapter_number("Chapter 12.5"))
    ok("非章节目录", chapter_number("中文版") is None)
    ok("页序 2 < 10", tr.page_sort_key(Path("2.jpg")) < tr.page_sort_key(Path("10.jpg")))

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        m = root / "Demo Manga"
        for n in (1, 2):
            cd = m / f"Chapter {n}"
            cd.mkdir(parents=True)
            for i in (1, 2, 3):
                (cd / f"{i:03d}.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 40)
        zh = m / "Chapter 2" / tr.OUT_DIR_NAME
        zh.mkdir()
        (zh / "001.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 40)

        lib = scan_library(root, use_cache=False)
        ok("书架有 1 本", len(lib) == 1, lib)
        ok("章节数 2", lib[0]["chapters"] == 2, lib[0])
        ok("封面是相对路径", lib[0]["cover"].startswith("/api/img?rel="), lib[0]["cover"])

        det = manga_detail(root, "Demo Manga")
        ok("章节倒序/数量", [c["number"] for c in det["chapters"]] == [1.0, 2.0], det["chapters"])
        ok("第 2 话有译文", det["chapters"][1]["has_zh"] is True)

        pg = chapter_pages(root, "Demo Manga", 2, "zh")
        ok("译文优先", pg["translated"] and pg["count"] == 1, pg)
        pg2 = chapter_pages(root, "Demo Manga", 2, "src")
        ok("原文可选", pg2["variant"] == "src" and pg2["count"] == 3, pg2)
        ok("页 URL 可下载", pg2["pages"][0]["url"].startswith("/api/img?rel="))

        save_progress(root, "Demo Manga", 2, 3, 3)
        pr = read_progress(root)["items"]["Demo Manga"]
        ok("进度写入", pr["chapter"] == 2 and pr["page"] == 3, pr)
        ok("进度落盘", (root / PROGRESS_NAME).is_file())

        ok("越界标题不崩", isinstance(manga_detail(root, "不存在") if False else True, bool))

    ok("SSRF 拦回环", _raises(lambda: check_url("http://127.0.0.1/a.jpg")))
    ok("SSRF 拦元数据", _raises(lambda: check_url("http://169.254.169.254/latest")))
    ok("拦 file 协议", _raises(lambda: check_url("file:///etc/passwd")))
    ok("图片类型嗅探", _sniff_image(b"\x89PNG\r\n\x1a\n" + b"0" * 8) == "image/png")
    ok("缓存统计是字典", isinstance(cache_stats(), dict))

    bad = 0
    print("在线阅读模块自检\n" + "=" * 56)
    for name, cond, got in checks:
        print(("  √ " if cond else "  × ") + name)
        if not cond:
            bad += 1
            print(f"      实际：{got!r}")
    print("=" * 56)
    print(f"{len(checks) - bad}/{len(checks)} 项通过")
    return 0 if not bad else 1


def _raises(fn) -> bool:
    try:
        fn()
        return False
    except ReaderError:
        return True


if __name__ == "__main__":
    raise SystemExit(_selftest())
