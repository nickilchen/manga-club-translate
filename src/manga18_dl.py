#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
manga18.club 漫画下载 / 离线缓存工具（核心 + 命令行界面）

特点
----
* 纯 Python 标准库实现，不需要 pip install 任何东西（Python 3.8+）
* 搜索漫画、列出章节目录、按范围批量下载、断点续传
* 图片地址解析采用「多级回退」策略：静态 HTML -> 内联 JS/JSON -> 站点 AJAX 接口自动探测，
  站点改版后一般不用改代码；实在解析不到时会导出调试文件方便排查
* 多线程下载、自动重试、按内容嗅探真实图片格式
* 可选打包成 CBZ（带 ComicInfo.xml，可直接丢进大多数漫画阅读器）
* 支持 HTTP/HTTPS 代理（本站大陆直连通常不通，建议挂代理）

常用命令
--------
  # 搜索
  python manga18_dl.py search "secret class"

  # 查看某本漫画的章节目录
  python manga18_dl.py chapters https://manga18.club/manhwa/secret-class

  # 下载全部章节
  python manga18_dl.py download https://manga18.club/manhwa/secret-class --all

  # 只下第 1~10 章和第 15 章，打包 CBZ，走本地代理
  python manga18_dl.py download https://manga18.club/manhwa/secret-class \
      --chapters 1-10,15 --cbz --proxy http://127.0.0.1:7890

  # 只下最近 5 章
  python manga18_dl.py download <url> --latest 5

  # 排查图片解析问题（会导出 HTML 到 ./debug）
  python manga18_dl.py probe <章节或漫画地址>

  # 图形界面
  python manga18_gui.py

免责声明：仅供个人学习与离线阅读使用，请勿用于传播或商业用途。
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import re
import socket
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
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# 常量
# --------------------------------------------------------------------------

BASE = "https://manga18.club"
CDN = "https://cdn.manga18.club"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

IMG_EXT = ("jpg", "jpeg", "png", "webp", "gif", "avif", "bmp", "tiff", "tif")
EXT_ALT = "|".join(IMG_EXT)

# 站点周边素材（封面、国旗、logo、表情、广告位……）一律不算漫画页
JUNK_RE = re.compile(
    r"(?:/covers?/|cover_thumb|/flag/|new\.gif|/logos?|logo\.|/avatars?/|/users?/|/user-\d+"
    r"|/emoji/|/icons?/|/favicon|/ads?/|/advert|/banners?/|/promo/|/sponsor"
    r"|/theme/|/static/|/assets/|/css/|/js/|/thumbs?/|/thumbnails?/"
    r"|spacer\.|blank\.|loading\.|ajax-loader|placeholder|pixel\.|/track|/count)",
    re.I,
)

DEFAULT_CONFIG_NAME = "manga18_config.json"
SOURCE_META_NAME = ".source.json"      # 每话：来源话号 / 源站 / 原始 URL
MANGA_META_NAME = ".manga.json"        # 每本：源站与「话号 ↔ 源站章节」映射


def read_json_file(path: Path) -> dict:
    try:
        obj = json.loads(Path(path).read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def write_json_file(path: Path, obj: dict) -> None:
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(p)
    except OSError:
        pass


def clear_chapter_cache(folder: Path) -> None:
    """清掉一章已下载的散图与 _zh 产物（换源/页清单变化/去杂图后重下用）。"""
    try:
        for p in list(folder.iterdir()):
            if p.is_file() and (p.suffix.lower().lstrip(".") in IMG_EXT or p.suffix == ".part"):
                p.unlink()
    except OSError:
        pass
    zh = folder / "_zh"
    if zh.is_dir():
        try:
            for p in zh.iterdir():
                if p.is_file():
                    p.unlink()
        except OSError:
            pass


def chapter_folder_name(chapter: "Chapter") -> str:
    return "Chapter " + fmt_chapter_number(chapter.number)


def set_active_source(base: str, cdn: str = "") -> None:
    """切换当前源站（供 webapp 的源站注册表调用；Pipeline 仍可显式传入）。"""
    global BASE, CDN
    if base:
        BASE = base.rstrip("/")
    if cdn:
        CDN = cdn.rstrip("/")
    elif base:
        host = host_of(base)
        CDN = f"https://cdn.{host}" if host and not host.startswith("cdn.") else base


def default_config_path() -> Path:
    return Path(__file__).resolve().parent / DEFAULT_CONFIG_NAME


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------

def safe_name(name: str, fallback: str = "untitled", maxlen: int = 120) -> str:
    """把任意字符串变成本地文件系统安全的文件名/目录名。"""
    name = re.sub(r"[\x00-\x1f\x7f]", "", str(name or "")).strip()
    name = re.sub(r'[<>:"/\\|?*]', "_", name)
    name = re.sub(r"\s+", " ", name)
    name = name.strip(" .")
    if not name:
        name = fallback
    if len(name) > maxlen:
        name = name[:maxlen].rstrip(" .")
    # Windows 保留名
    if re.fullmatch(r"(?i)(con|prn|aux|nul|com\d|lpt\d)", name):
        name = "_" + name
    return name


def unescape_url(u: str) -> str:
    """还原 JS 字符串里的转义斜杠、HTML 实体。"""
    u = u.replace("\\/", "/").replace("\\u002F", "/").replace("\\u002f", "/")
    u = u.replace("&amp;", "&").replace("&#38;", "&")
    return u.strip()


def absolutize(u: str, page_url: str) -> str:
    """把各种写法的地址补全成绝对地址（含 //host/x 这种协议相对写法）。"""
    if not u:
        return ""
    u = unescape_url(u)
    if u.startswith("http://") or u.startswith("https://"):
        return u
    # urljoin 能正确处理 //host/path（沿用当前页面协议）、/path、相对路径
    return urllib.parse.urljoin(page_url or BASE + "/", u)


def host_of(u: str) -> str:
    try:
        return (urllib.parse.urlparse(u).hostname or "").lower()
    except Exception:
        return ""


def clean_html_text(s: str) -> str:
    s = re.sub(r"<[^>]+>", " ", s or "")
    s = s.replace("&nbsp;", " ").replace("&amp;", "&").replace("&#39;", "'").replace("&quot;", '"')
    return re.sub(r"\s+", " ", s).strip()


def parse_description(html: str, limit: int = 600) -> str:
    """漫画简介：优先 og:description / meta description，用于源站预览。"""
    pats = (
        r"""<meta\b[^>]+(?:property|name)\s*=\s*["'](?:og:description|description)["'][^>]+content\s*=\s*["']([^"']+)["']""",
        r"""<meta\b[^>]+content\s*=\s*["']([^"']+)["'][^>]+(?:property|name)\s*=\s*["'](?:og:description|description)["']""",
    )
    for rx in pats:
        m = re.search(rx, html or "", re.I | re.S)
        if m:
            text = clean_html_text(m.group(1))
            if text:
                return text[:limit]
    return ""


def fmt_chapter_number(n: float) -> str:
    if abs(n - round(n)) < 1e-9:
        return str(int(round(n)))
    return ("%g" % n)


def parse_chapter_spec(spec: str, available: Sequence[float]) -> List[float]:
    """把 '1-10,15,20.5' 这类写法解析成章节号列表（按 available 过滤）。"""
    if not spec:
        return []
    wanted: List[float] = []
    for part in str(spec).split(","):
        part = part.strip()
        if not part:
            continue
        m = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*[-~]\s*([0-9]+(?:\.[0-9]+)?)", part)
        if m:
            lo, hi = float(m.group(1)), float(m.group(2))
            if lo > hi:
                lo, hi = hi, lo
            wanted += [n for n in available if lo - 1e-9 <= n <= hi + 1e-9]
            continue
        m = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)", part)
        if m:
            wanted.append(float(m.group(1)))
    seen, out = set(), []
    for n in wanted:
        if n not in seen:
            seen.add(n)
            out.append(n)
    return out


def sniff_image_ext(data: bytes, url: str = "") -> str:
    """按文件头判断真实图片格式，失败则退回 URL 后缀。"""
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        brand = data[8:12]
        if brand in (b"avif", b"avis"):
            return "avif"
        if brand in (b"heic", b"heix", b"mif1", b"msf1"):
            return "heic"
    if data[:2] == b"BM":
        return "bmp"
    m = re.search(r"\.([A-Za-z0-9]{3,4})(?:[?#]|$)", url or "")
    if m:
        ext = m.group(1).lower()
        if ext in IMG_EXT:
            return "jpg" if ext == "jpeg" else ext
    return "jpg"


# --------------------------------------------------------------------------
# HTTP 客户端
# --------------------------------------------------------------------------

class SiteError(RuntimeError):
    pass


class Client:
    """带重试、超时、代理、Cookie 的轻量 HTTP 客户端。"""

    def __init__(
        self,
        proxy: str = "",
        cookie: str = "",
        timeout: float = 30.0,
        retries: int = 3,
        img_timeout: float = 20.0,
        img_retries: int = 2,
        log: Optional[Callable[[str], None]] = None,
        base: str = "",
    ) -> None:
        self.timeout = timeout
        self.retries = max(1, int(retries))
        self.img_timeout = max(5.0, float(img_timeout))
        self.img_retries = max(1, int(img_retries))
        self.cookie = (cookie or "").strip()
        self.base = (base or BASE).rstrip("/")
        self.log = log or (lambda msg: None)
        self._lock = threading.Lock()
        self._tls = threading.local()
        self._impersonate = (os.environ.get("MANGA_IMPERSONATE") or "chrome").strip() or "chrome"
        try:
            from curl_cffi import requests as _curl_requests
            self._curl_mod = _curl_requests
        except Exception:  # noqa: BLE001 —— 没装 curl_cffi 时退回 urllib
            self._curl_mod = None

        handlers: List[urllib.request.BaseHandler] = []
        if proxy:
            handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        else:
            # 显式读取环境变量中的代理设置（很多梯子会设置 it）
            env_proxy = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY")
            if env_proxy:
                handlers.append(urllib.request.ProxyHandler({"http": env_proxy, "https": env_proxy}))
        handlers.append(urllib.request.HTTPCookieProcessor(_make_cookiejar()))
        self.opener = urllib.request.build_opener(*handlers)
        self.proxy = proxy

    # -- 底层请求 --------------------------------------------------------
    def _headers(self, referer: str = "", accept: str = "") -> dict:
        h = {
            "User-Agent": UA,
            "Accept": accept or "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",
            "Connection": "close",
        }
        if referer:
            h["Referer"] = referer
        if self.cookie:
            h["Cookie"] = self.cookie
        return h

    def _curl(self):
        """按线程复用一个模拟浏览器的 curl_cffi 会话（TLS/HTTP2 指纹接近真实 Chrome）。

        Cloudflare 常按 TLS 指纹/HTTP 版本拦截标准库 urllib（返回 403 或校验页），
        而普通浏览器正常。可用 MANGA_IMPERSONATE 指定指纹（如 chrome/safari/edge）。
        没装 curl_cffi 时返回 None，自动退回 urllib。
        """
        mod = getattr(self, "_curl_mod", None)
        if mod is None:
            return None
        sess = getattr(self._tls, "session", None)
        if sess is None:
            kw = {"impersonate": self._impersonate}
            if self.proxy:
                kw["proxies"] = {"http": self.proxy, "https": self.proxy}
            try:
                sess = mod.Session(trust_env=True, **kw)
            except TypeError:
                sess = mod.Session(**kw)
            self._tls.session = sess
        return sess

    @staticmethod
    def _challenge_hint(text: str) -> str:
        """识别常见 Cloudflare 拦截页并给出可操作的原因；正常页面返回空串。"""
        low = (text or "")[:4000].lower()
        if "error 1034" in low or "edge ip restricted" in low:
            return "Cloudflare Error 1034：当前服务出口 IP 被源站拒绝，请配置可用的 HTTP 代理或切换源站"
        if "cf-challenge" in low or "challenge-platform" in low or "<title>just a moment" in low:
            return "Cloudflare 人机校验拦截（HTTP 挑战页）；可在「设置 → Cookie」填 cf_clearance，或改用代理"
        return ""

    def request(self, url: str, referer: str = "", binary: bool = False,
                timeout: Optional[float] = None, retries: Optional[int] = None) -> bytes:
        accept = "image/avif,image/webp,image/apng,image/*,*/*;q=0.8" if binary else ""
        to = float(timeout if timeout is not None else self.timeout)
        tries = max(1, int(retries if retries is not None else self.retries))
        last_err: object = ""
        for attempt in range(1, tries + 1):
            code = 0
            data = b""
            try:
                sess = self._curl()
                if sess is not None:
                    resp = sess.request("GET", url, headers=self._headers(referer, accept),
                                        timeout=to, allow_redirects=True)
                    code = int(resp.status_code)
                    data = resp.content or b""
                else:
                    req = urllib.request.Request(url, headers=self._headers(referer, accept))
                    with self.opener.open(req, timeout=to) as resp:
                        return resp.read()
            except urllib.error.HTTPError as e:
                code = int(e.code)
                last_err = e
            except Exception as e:  # noqa: BLE001 —— 网络层错误、TLS/超时等统一重试
                last_err = e
                reason = getattr(e, "reason", None) or str(e)
                if attempt == 1:
                    self.log(f"  ! 连接失败（{reason}），正在重试…")
                time.sleep(min(1.5 * attempt, 6.0))
                continue
            if 200 <= code < 400:
                return data
            last_err = code
            if code in (429, 500, 502, 503, 504, 520, 521, 522, 524):
                time.sleep(min(2.0 * attempt, 8.0))
                continue
            if code in (401, 403):
                # 防盗链：换 Referer 再试
                if referer:
                    referer = self.base + "/"
                    time.sleep(0.6)
                    continue
                raise SiteError(f"HTTP {code}（可能需要代理或站点要求验证）: {url}")
            if code == 404:
                raise SiteError(f"HTTP 404，地址不存在: {url}")
            time.sleep(0.8 * attempt)
        raise SiteError(f"请求失败（已重试 {tries} 次）: {url}\n  最后错误: {last_err}")

    def get_bytes(self, url: str, referer: str = "") -> bytes:
        # 图片用更短的超时 + 更少的重试：单张卡住不该拖垮整章
        return self.request(url, referer=referer, binary=True,
                            timeout=self.img_timeout, retries=self.img_retries)

    @staticmethod
    def _looks_like_html(data: bytes) -> bool:
        head = (data or b"")[:512].lstrip().lower()
        return head.startswith((b"<!doctype", b"<html", b"<head", b"<body", b"<?xml")) \
            or b"<html" in head or b"just a moment" in head or b"cf-challenge" in head

    def get_image(self, url: str, referer: str = "",
                  alt_urls: Sequence[str] = ()) -> bytes:
        """下载图片；CDN 返回 200+HTML（防盗链/人机校验）时换 Referer 与镜像主机重试。

        日志里的「返回的是网页而不是图片」大多是 CDN 对某个 Referer 返回了拦截页，
        同一地址换个 Referer 或同路径备用主机常能直接拿到图，不能一次失败就丢页。
        """
        tries: List[Tuple[str, str]] = []
        refs: List[str] = []
        pr = urllib.parse.urlparse(referer or "")
        origin_ref = f"{pr.scheme}://{pr.netloc}/" if pr.scheme and pr.netloc else ""
        for r in (referer, origin_ref, self.base + "/"):
            if r and r not in refs:
                refs.append(r)
        for u in [url] + list(alt_urls):
            if u and u not in [x[0] for x in tries]:
                for r in refs[:3]:
                    tries.append((u, r))
        last = ""
        for i, (u, ref) in enumerate(tries):
            try:
                data = self.get_bytes(u, referer=ref)
            except SiteError as e:
                last = str(e).splitlines()[0]
                continue
            if data and len(data) >= 64 and not self._looks_like_html(data):
                return data
            last = ("返回的是网页而不是图片（可能被拦截/需要验证）"
                    if self._looks_like_html(data) else "图片内容为空或过短")
            if i + 1 < len(tries):
                time.sleep(min(0.25 * (i % 3 + 1), 0.8))
        raise SiteError(f"{last}（已重试 {len(tries)} 次）: {url}")

    def get_text(self, url: str, referer: str = "") -> str:
        raw = self.request(url, referer=referer)
        text = _decode(raw)
        hint = self._challenge_hint(text)
        if hint:
            raise SiteError(f"{hint}: {url}")
        return text

    def exists(self, url: str, referer: str = "") -> bool:
        """只发 HEAD，判断图片在不在（探测 CDN 页码规律时用，避免白下整张图）。"""
        sess = self._curl()
        if sess is not None:
            try:
                r = sess.request("HEAD", url,
                                 headers=self._headers(referer, "image/avif,image/webp,image/*,*/*;q=0.8"),
                                 timeout=self.img_timeout, allow_redirects=True)
                code = int(r.status_code)
                if 200 <= code < 400:
                    return True
                if code in (401, 403):
                    return self._exists_get(url, referer)
                return False
            except Exception:  # noqa: BLE001 —— 探测失败就当不存在
                return False
        req = urllib.request.Request(url, method="HEAD",
                                     headers=self._headers(referer, "image/avif,image/webp,image/*,*/*;q=0.8"))
        try:
            with self.opener.open(req, timeout=self.img_timeout) as resp:
                return 200 <= getattr(resp, "status", 200) < 400
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                return self._exists_get(url, referer)
            return False
        except Exception:  # noqa: BLE001 —— 探测失败就当不存在
            return False

    def _exists_get(self, url: str, referer: str) -> bool:
        """HEAD 被拒（有些 CDN 不允许 HEAD）时，退回 GET 只取 1 字节。"""
        sess = self._curl()
        if sess is not None:
            try:
                h = self._headers(referer or self.base + "/", "image/avif,image/webp,image/*,*/*;q=0.8")
                h["Range"] = "bytes=0-0"
                r = sess.request("GET", url, headers=h, timeout=self.img_timeout, allow_redirects=True)
                return 200 <= int(r.status_code) < 400
            except Exception:  # noqa: BLE001
                return False
        req = urllib.request.Request(url, headers=self._headers(referer or self.base + "/",
                                                                "image/avif,image/webp,image/*,*/*;q=0.8"))
        req.add_header("Range", "bytes=0-0")
        try:
            with self.opener.open(req, timeout=self.img_timeout) as resp:
                resp.read(1)
                return 200 <= getattr(resp, "status", 200) < 400
        except Exception:  # noqa: BLE001
            return False


def _make_cookiejar():
    import http.cookiejar

    return http.cookiejar.CookieJar()


def _decode(raw: bytes, headers: Optional[dict] = None) -> str:
    if raw[:3] == b"\xef\xbb\xbf":
        raw = raw[3:]
    for enc in ("utf-8", "gb18030", "big5", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _looks_like_json(text: str) -> bool:
    t = (text or "").lstrip()
    return t.startswith("{") or t.startswith("[")


def _try_json(text: str):
    try:
        return json.loads(text)
    except Exception:
        return None


# --------------------------------------------------------------------------
# 解析：图片地址
# --------------------------------------------------------------------------

_ATTR_ORDER = (
    "data-src", "data-original", "data-lazy-src", "data-url", "data-image",
    "data-cfsrc", "data-echo", "data-lazy", "src", "srcset", "data-srcset",
)
_IMG_TAG_RE = re.compile(r"<img\b[^>]*>", re.I | re.S)
_ANCHOR_RE = re.compile(r"<a\b([^>]*)>(.*?)</a>", re.I | re.S)
# 章节列表不一定是 <a>：不少站用下拉框选章节（<option value="/manhwa/x/12">），
# 或者懒加载把地址塞在 data-href 里。只认 <a> 就会「话数不全」。
_OPTION_RE = re.compile(r"<option\b([^>]*)>(.*?)</option>", re.I | re.S)
_DATA_LINK_RE = re.compile(r"""data-(?:href|url|link|chapter-url)\s*=\s*["']([^"']+)["']""", re.I)
# 注意：JS 里斜杠常被转义成 \/ ，所以两种写法都要认
_JS_ABS_RE = re.compile(r"""["'](https?:[\\/]{2}[^"'\s<>]+?)["']""", re.I)
_JS_REL_RE = re.compile(
    r'["\']((?:[\\/]{1,2})(?:manga|images?|uploads?|media|content|data|files)[\\/][^"\'\s<>]+?)["\']',
    re.I,
)


def _source_host_set(base: str = "", cdn: str = "") -> set:
    out = {"manga18.club", "cdn.manga18.club", "manga18fx.com", "cdn.manga18fx.com"}
    for u in (base, cdn, BASE, CDN):
        h = host_of(u)
        if h:
            out.add(h)
    return out


def _score_image(url: str, base: str = "", cdn: str = "") -> int:
    """给候选图片打分，用来筛掉站点素材、导航链接和第三方图。

    只有真的像图片地址才留：带图片扩展名，或路径是 images/uploads 这类图床接口。
    否则站内导航（/manga-genre/romance、/manga/xxx）会因「同域名」被误当候选图。
    """
    if not url:
        return -99
    if JUNK_RE.search(url):
        return -50
    has_ext = bool(re.search(r"\.(" + EXT_ALT + r")(?:[?#]|$)", url, re.I))
    image_ish = has_ext or bool(re.search(
        r"/(?:images?|img|uploads?|photos?|files?|media)(?:/|$|\?)|"
        r"/(?:api|ajax)/[^\s]*(?:image|img|photo|picture)", url, re.I))
    if not image_ish:
        return -30                          # 页面/导航/接口地址，不是图片
    score = 3 if has_ext else 1
    h = host_of(url)
    hosts = _source_host_set(base, cdn)
    if any(h == x or h.endswith("." + x) for x in hosts):
        score += 2                           # 当前源站 / 已知 CDN 域（兼容自定义镜像）
    elif h:
        score -= 4                           # 第三方域名（统计、广告）
    if re.search(r"/(?:chapter|chap|ch|chapters|page|scan|view|comic)s?/", url, re.I):
        score += 1
    if re.search(r"/\d{1,4}\.\w{3,4}(?:[?#]|$)", url):
        score += 1
    return score


def raw_candidates(html: str, page_url: str) -> List[str]:
    """把 HTML/内联 JS 里所有像图片地址的字符串捞出来（按文档顺序去重）。

    关键点：每个候选都带上「在文档中的位置」，最后按位置排序 —— 这样无论
    图片是写在 <img data-src>、内联 JS 数组还是 JSON 里，都能还原出正确的页码顺序。
    """
    entries: List[Tuple[int, str]] = []

    def add(u: str, pos: int) -> None:
        u = absolutize(u, page_url)
        if u and not u.startswith("data:"):
            entries.append((pos, u))

    # 1) 整段文本里被引号包住的地址（覆盖 var images=[...] 这类内联 JS/JSON）
    for m in _JS_ABS_RE.finditer(html):
        add(m.group(1), m.start())
    # 2) 相对路径
    for m in _JS_REL_RE.finditer(html):
        add(m.group(1), m.start())
    # 3) <img> 的各种懒加载属性 / srcset
    for tag in _IMG_TAG_RE.finditer(html):
        t = tag.group(0)
        for attr in _ATTR_ORDER:
            pat = re.compile(r"\b" + re.escape(attr) + r"\s*=\s*[\"']([^\"']+)[\"']", re.I)
            for m in pat.finditer(t):
                v = m.group(1).strip()
                if attr.endswith("srcset"):
                    for part in v.split(","):
                        p = part.strip().split(" ")[0]
                        if p:
                            add(p, tag.start())
                else:
                    add(v, tag.start())
    # 4) <a href> 直链图片
    for m in _ANCHOR_RE.finditer(html):
        attrs = m.group(1)
        hm = re.search(r"""href\s*=\s*["']([^"']+)["']""", attrs, re.I)
        if hm and re.search(r"\.(" + EXT_ALT + r")(?:[?#]|$)", hm.group(1), re.I):
            add(hm.group(1), m.start())

    # 按文档顺序排列后再去重（保序）
    entries.sort(key=lambda x: x[0])
    seen, uniq = set(), []
    for _pos, u in entries:
        key = u.split("#")[0]
        if key in seen:
            continue
        seen.add(key)
        uniq.append(u)
    return uniq


def _score_candidates(urls: Sequence[str], base: str = "", cdn: str = "") -> List[str]:
    """先按素材规则粗筛，粗筛后为空就放宽一档。"""
    strong = [u for u in urls if _score_image(u, base, cdn) >= 3]
    return strong or [u for u in urls if _score_image(u, base, cdn) > 0]


# --------------------------------------------------------------------------
# Base64 内页
#
# 本站（manga18.club）把这一章所有内页地址做了 Base64 编码后塞在页面尾部的
# JS 数组里，再用一段混淆脚本逐张注入 <div id="chapter_boxImages">：
#
#     var slides_p_path = ["aHR0cHM6Ly9jZG4ubWFuZ2ExOC5jbHViLy4uLzAxLmpwZw==", ...];
#
# 所以静态 HTML 里既没有 <img> 也没有明文地址 —— 必须把 Base64 解出来。
# --------------------------------------------------------------------------

# 只认「长度够长、字符集完全合法」的串，避免把普通单词当成 Base64
_B64_RE = re.compile(r"""["']([A-Za-z0-9+/]{16,}={0,2})["']""")


def _b64_decode_text(s: str) -> str:
    """严格解码；不是合法 Base64（或解出来不是文本）就返回空串。"""
    try:
        raw = base64.b64decode(s + "=" * (-len(s) % 4), validate=True)
    except Exception:  # binascii.Error / ValueError
        return ""
    if not raw or b"\x00" in raw:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return ""


def _looks_like_page_url(s: str) -> bool:
    if not s or len(s) > 600 or len(s) < 8:
        return False
    if not (s.startswith(("http://", "https://", "//", "/"))):
        return False
    if "\n" in s or " " in s:
        return False
    return bool(re.search(r"\.(" + EXT_ALT + r")(?:[?#]|$)", s, re.I))


def decode_base64_images(html: str, page_url: str = "") -> List[str]:
    """把页面里 Base64 编码的内页地址解出来（按文档顺序去重）。

    做了三层过滤，避免误伤：字符集必须严格合法、解出来必须是文本、
    且必须真的像个图片地址（协议/路径开头 + 图片扩展名）。
    """
    out: List[str] = []
    seen = set()
    for m in _B64_RE.finditer(html):
        dec = _b64_decode_text(m.group(1))
        if not _looks_like_page_url(dec):
            continue
        u = absolutize(unescape_url(dec), page_url)
        if u and u not in seen:
            seen.add(u)
            out.append(u)
    return out


# 页码 + 可选分隔后缀（1-205.jpg、2-96205.jpg：后缀是站点令牌/时间戳，长度不固定）
_SEQ_RE = re.compile(r"^0*([0-9]{1,4})(?:[._-][0-9]{1,8})?(?:\.[A-Za-z0-9]{2,5})?$")


def _dir_key(u: str) -> Tuple[str, str]:
    p = urllib.parse.urlparse(u)
    d = p.path.rsplit("/", 1)[0] + "/"
    return (p.netloc.lower(), d)


def _seq_num(u: str) -> Optional[int]:
    """从文件名里取页码，'001.jpg' -> 1，'148-5.webp' -> 148，'cover_thumb_2' -> None。"""
    fn = urllib.parse.urlparse(u).path.rsplit("/", 1)[-1]
    m = _SEQ_RE.match(fn)
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


def group_by_dir(urls: Sequence[str]) -> "Dict[Tuple[str, str], List[Tuple[int, str, Optional[int]]]]":
    groups: Dict[Tuple[str, str], List[Tuple[int, str, Optional[int]]]] = {}
    for pos, u in enumerate(urls):
        groups.setdefault(_dir_key(u), []).append((pos, u, _seq_num(u)))
    return groups


def _group_score(items: Sequence[Tuple[int, str, Optional[int]]]) -> float:
    """一组图片「像不像一章的连续内页」：编号越多、越密集、越从 1 开始，分越高。"""
    nums = sorted({n for _p, _u, n in items if n is not None})
    if len(nums) < 2:
        return -1.0
    span = nums[-1] - nums[0] + 1
    density = len(nums) / max(1, span)
    score = len(nums) * (1.0 + density)
    if nums[0] <= 3:
        score += 5.0
    return score


def _page_tokens(page_url: str) -> set:
    """从章节页地址里取出可用来比对的词。

    /manhwa/secret-class/chapter-314
      -> {manhwa, secret, class, chapter, chapter-314}
    整段末级路径也作为一个词，这样 /manga/secret-class/chapter-314/ 能同时命中
    secret、class、chapter、chapter-314 四个，而其它目录基本命中不到。
    """
    path = urllib.parse.urlparse(page_url or "").path.lower().strip("/")
    if not path:
        return set()
    toks = {t for t in re.split(r"[/_\-.]", path) if len(t) >= 3}
    last = path.rsplit("/", 1)[-1]
    if len(last) >= 3:
        toks.add(last)
    # 通用路由段（/manhwa/、/manga/、/chapter/）不能用来认目录，否则站内任意
    # /manga/xxx/ 或域名里的 manga18 都会误命中
    return toks - {"manga", "manhwa", "comic", "comics", "chapter", "chapters", "chap", "read", "online"}


def _matches_page(dir_str: str, tokens: set) -> int:
    if not tokens:
        return 0
    d = dir_str.lower()
    return sum(1 for t in tokens if t in d)


def _is_clean_run(items: Sequence[Tuple[int, str, Optional[int]]], min_count: int = 2) -> bool:
    """这一组是不是「一段连续编号」的图片（001、002、003…）。"""
    nums = sorted({n for _p, _u, n in items if n is not None})
    if len(nums) < min_count:
        return False
    span = nums[-1] - nums[0] + 1
    return len(nums) / max(1, span) >= 0.8


_CHAPTER_SEG_RE = re.compile(r"^(?:chapter|chap|ch)[-_]?([0-9]+(?:\.[0-9]+)?)$", re.I)


def _num_token(s: str) -> Optional[float]:
    """章节 slug 里的数字：`chapter-79` / `79` / `148-5` -> 79 / 79 / 148.5。"""
    s = (s or "").strip()
    if not re.fullmatch(r"[0-9]+(?:[.-][0-9]+)?", s):
        return None
    try:
        return float(s.replace("-", "."))
    except ValueError:
        return None


def chapter_number_from_url(url: str) -> Optional[float]:
    """从章节页地址提取话号（只认末段，避免把漫画 slug 里的数字误当话号）。"""
    try:
        parts = [p for p in urllib.parse.urlparse(url or "").path.split("/") if p]
    except Exception:
        return None
    if not parts:
        return None
    last = parts[-1]
    m = _CHAPTER_SEG_RE.match(last)
    if m:
        return _num_token(m.group(1))
    return _num_token(last)


def _image_dir_chapter_num(url: str) -> Optional[float]:
    """从图片所在目录里提取显式章节号；没有显式标记返回 None。"""
    try:
        parts = [p for p in urllib.parse.urlparse(url or "").path.split("/") if p]
    except Exception:
        return None
    if parts and re.search(r"\.(" + EXT_ALT + r")$", parts[-1], re.I):
        parts = parts[:-1]
    for seg in reversed(parts):
        m = _CHAPTER_SEG_RE.match(seg)
        if m:
            return _num_token(m.group(1))
        # 纯数字目录仅认紧邻文件名的最后一层，避免把域名/年份当章节
        if seg and re.fullmatch(r"[0-9]{1,5}(?:[.-][0-9]{1,3})?", seg) and seg == parts[-1]:
            n = _num_token(seg)
            if n is not None:
                return n
    return None


def chapter_url_mismatch(img_url: str, page_url: str) -> bool:
    """图片目录明确指向另一话时返回 True（例如选 79 却拿到 chapter-1 的图）。

    只在两边都带显式章节标记且整数话号不同时判冲突，避免误伤 79 / 79-2
    （某些站用 -2 表示同一话的下一页组）或没有章节目录的 CDN 布局。
    """
    want = chapter_number_from_url(page_url)
    got = _image_dir_chapter_num(img_url)
    if want is None or got is None:
        return False
    return int(want) != int(got)


def _canonical_url(html: str, page_url: str) -> str:
    """页面声明的规范地址（canonical / og:url），没有返回空串。"""
    m = re.search(
        r"""<link\b[^>]+rel\s*=\s*["'][^"']*canonical[^"']*["'][^>]*>""", html, re.I)
    tag = m.group(0) if m else ""
    hm = re.search(r"""href\s*=\s*["']([^"']+)["']""", tag, re.I) if tag else None
    if not hm:
        # 属性顺序反过来也认
        m = re.search(
            r"""<link\b[^>]+href\s*=\s*["']([^"']+)["'][^>]+rel\s*=\s*["'][^"']*canonical""",
            html, re.I)
        hm = m if m else None
    if hm:
        return absolutize(hm.group(1), page_url)
    m = re.search(
        r"""<meta\b[^>]+property\s*=\s*["']og:url["'][^>]+content\s*=\s*["']([^"']+)["']""",
        html, re.I)
    if m:
        return absolutize(m.group(1), page_url)
    return ""


def _settle_group(items: Sequence[Tuple[int, str, Optional[int]]]) -> List[str]:
    """把一组候选取成有序图片列表：有编号就只保留编号图片并按页码排序。"""
    numbered = [it for it in items if it[2] is not None]
    if len({it[2] for it in numbered}) >= 2:
        use = numbered
    else:
        use = list(items)
    use.sort(key=lambda it: (it[2] if it[2] is not None else 10 ** 9, it[0]))
    return [u for _pos, u, _n in use]


def select_page_images(urls: Sequence[str], page_url: str = "") -> List[str]:
    """从候选里挑出真正的漫画内页，杂项宁缺毋滥。

    正文内页特征：同一目录下文件名按页码连续（001、002… 或 1-205、2-96205…），
    且目录通常能和章节地址对上（slug / 话号）。站点素材（logo、favicon、封面、
    相关推荐缩略图、头像、广告图）散落在别的目录甚至别的域名。

    关键原则：**选不出可靠分组时不能原样返回全部候选** —— 那会把整页的站内
    素材当正文下下来。单组且无法判断命名规律时才保留（兼容随机文件名 CDN），
    多组且没有连续编号时只认与章节地址匹配的那一组，否则交给上层 AJAX/探测。
    """
    if page_url:
        urls = [u for u in urls if not chapter_url_mismatch(u, page_url)]
    # 同一路径带不同查询串/参数只算一张（避免缩略图/大图各占一页）
    seen, uniq = set(), []
    for u in urls:
        key = re.sub(r"[?#].*$", "", u)
        if key not in seen:
            seen.add(key)
            uniq.append(u)
    urls = uniq
    if not urls:
        return []

    groups = group_by_dir(urls)
    tokens = _page_tokens(page_url)
    scored = [(sc, k, items) for k, items in groups.items()
              if (sc := _group_score(items)) > 0]

    def _matches(k) -> int:
        # 只看目录路径（不看域名，manga18fx 域名里就带 manga，会让所有站内图命中）
        return _matches_page(k[1], tokens) if tokens else 0

    def _dir_is_chapter(k) -> bool:
        if _matches(k) > 0:
            return True
        # 兼容纯数字/令牌目录（fx: /online/1079/325/）
        return _image_dir_chapter_num("https://x" + k[1] + "001.jpg") == chapter_number_from_url(page_url)

    # 第一档：目录和章节地址对得上，且是一段编号图片 —— 最硬的证据
    matched = [(m, _is_clean_run(items), sc, len(items), k, items)
               for sc, k, items in scored if (m := _matches(k)) > 0]
    if matched:
        matched.sort(key=lambda x: (-x[0], -int(x[1]), -x[2], -x[3]))
        best = _settle_group(matched[0][5])
        if best:
            return best

    # 第二档：没有目录匹配时，只认「编号连续的完整一组」
    if scored:
        scored.sort(key=lambda x: (-x[0], -len(x[2])))
        clean = [(sc, k, items) for sc, k, items in scored
                 if _is_clean_run(items) and len({it[2] for it in items if it[2] is not None}) >= 2]
        if clean:
            return _settle_group(clean[0][2])

    # 没有可识别的连续编号：只有目录能对上本章（slug/话号）才整组保留
    # （兼容随机文件名 CDN，同时避免把 /images/logo 之类的单目录素材当正文）
    if len(groups) == 1:
        k, items = next(iter(groups.items()))
        if _dir_is_chapter(k):
            return _settle_group(items)
        return []
    hit = [items for k, items in groups.items() if _dir_is_chapter(k)]
    if len(hit) == 1:
        return _settle_group(hit[0])
    return []


def collect_image_candidates(html: str, page_url: str, base: str = "",
                             cdn: str = "") -> List[str]:
    """捞图片 + 过滤 + 切出正文内页。

    Base64 数组优先级最高：它是站点「明确声明」的内页清单，比从 HTML 里
    猜出来的候选可靠得多（页面上还挂着推荐位缩略图，猜容易猜错）。
    只有解析不出 Base64 时，才回退到扫描 HTML。
    """
    b64 = _score_candidates(decode_base64_images(html, page_url), base, cdn)
    if len(b64) >= 2:
        return select_page_images(b64, page_url)
    if len(b64) == 1:
        u = b64[0]
        if chapter_url_mismatch(u, page_url):
            return []
        return [u]
    return select_page_images(
        _score_candidates(raw_candidates(html, page_url), base, cdn), page_url)


def analyze_candidates(html: str, page_url: str, base: str = "",
                       cdn: str = "") -> dict:
    """给 probe 用的诊断信息：候选数量、目录分组情况、最终选中了哪些。"""
    b64 = decode_base64_images(html, page_url)
    uniq = raw_candidates(html, page_url)
    scored = _score_candidates(uniq, base, cdn)
    chosen = collect_image_candidates(html, page_url, base, cdn)
    groups = sorted(group_by_dir(scored).items(), key=lambda kv: -len(kv[1]))
    return {"b64": b64, "raw": len(uniq), "scored": len(scored), "chosen": chosen, "groups": groups}


def _json_image_urls(obj, page_url: str = "", acc: Optional[List[str]] = None,
                     base: str = "", cdn: str = "") -> List[str]:
    """递归遍历 JSON，收集其中的图片地址。"""
    if acc is None:
        acc = []
    if isinstance(obj, str):
        s = unescape_url(obj)
        if (re.search(r"\.(" + EXT_ALT + r")(?:[?#]|$)", s, re.I)
                or _score_image(s, base, cdn) >= 3):
            acc.append(absolutize(s, page_url))
    elif isinstance(obj, dict):
        for v in obj.values():
            _json_image_urls(v, page_url, acc, base, cdn)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            _json_image_urls(v, page_url, acc, base, cdn)
    return acc


def _api_candidates(html: str, page_url: str, base: str = "") -> List[str]:
    """从内联 JS / data 属性里嗅探可能的 AJAX 接口。"""
    found: List[str] = []

    # 章节 id / 漫画 id
    ids = {}
    for key in ("chapter_id", "chapterId", "cid", "chap_id", "chapter-id"):
        m = re.search(key + r"""["']?\s*[:=]\s*["']?(\d{2,10})""", html, re.I)
        if m:
            ids[key] = m.group(1)

    # 内联 JS 里出现的接口路径
    for m in re.finditer(r"""["']([^"'\s]{2,200}?(?:ajax|api|json|chapter|image|page)[^"'\s]{0,120})["']""", html, re.I):
        s = m.group(1)
        if s.startswith(("http://", "https://", "//", "/")):
            found.append(absolutize(s, page_url))

    # 常见猜测
    src_base = (base or BASE).rstrip("/")
    for v in ids.values():
        found += [
            f"{src_base}/api/chapter/{v}",
            f"{src_base}/api/chapter/{v}/images",
            f"{src_base}/chapter/{v}/images",
            f"{src_base}/ajax/chapter/{v}",
            f"{src_base}/ajax/images/{v}",
        ]

    # data-* 属性里的接口
    for m in re.finditer(r"""data-(?:url|api|endpoint|ajax|src)\s*=\s*["']([^"']+)["']""", html, re.I):
        v = m.group(1)
        if re.search(r"ajax|api|json|chapter", v, re.I):
            found.append(absolutize(v, page_url))

    seen, out = set(), []
    for u in found:
        u = unescape_url(u)
        if u and u not in seen and u != page_url:
            seen.add(u)
            out.append(u)
    return out[:14]


def extract_images_from_html(html: str, page_url: str) -> List[str]:
    return collect_image_candidates(html, page_url)


# --------------------------------------------------------------------------
# 解析：章节列表 / 漫画信息
# --------------------------------------------------------------------------

_CH_NUM_RE = re.compile(r"(?:chapter|chap|ch)\W{0,3}([0-9]+(?:[.\-][0-9]+)?)", re.I)
_SLUG_NUM_RE = re.compile(r"([0-9]+(?:[.\-][0-9]+)?)")


@dataclass
class Chapter:
    number: float
    label: str
    url: str
    slug: str = ""

    @property
    def folder_name(self) -> str:
        return "Chapter " + fmt_chapter_number(self.number)

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Chapter {self.label} {self.url}>"


# 漫画详情页路径段：manga18.club 用 /manhwa/，manga18fx 等同源镜像用 /manga/。
# 统一认两种，便于同一套代码直接切到免 Cloudflare 的镜像站。
_MANGA_KIND = r"(?:manhwa|manga)"


def manga_slug_from_url(url: str) -> str:
    m = re.search(rf"/{_MANGA_KIND}/([^/?#]+)", url or "")
    return m.group(1) if m else ""


def is_chapter_url(url: str) -> bool:
    return bool(re.search(rf"/{_MANGA_KIND}/[^/?#]+/[^/?#]+", url or ""))


def _image_hosts(page_url: str, cdn: str = "") -> List[str]:
    """图片可能挂在哪些主机上。

    正式站是 cdn.manga18.club；但镜像站/自建站常把图片放在同域，
    所以当页面不在 manga18.club 上时，优先试它自己的主机。
    源站配置里另外给了 CDN 时也一并探测（多源站/自定义图床）。
    注意用 netloc 而不是 hostname —— 要保留端口（本机/自建站常带端口）。
    """
    p = urllib.parse.urlparse(page_url)
    netloc = (p.netloc or "").lower()
    host = host_of(page_url)
    own = f"{p.scheme or 'https'}://{netloc}" if netloc else ""
    out: List[str] = []
    if netloc and not host.endswith("manga18.club"):
        out.append(own)
    elif netloc:
        out.append(CDN)
    if cdn and cdn.rstrip("/") not in out:
        out.append(cdn.rstrip("/"))
    if not out:
        out.append(CDN)
    return out


def cdn_dir_candidates(chapter_url: str, cdn: str = "") -> List[str]:
    """按 CDN 的目录规律，推出这一章内页可能所在的目录（末尾带 /）。

    实测规律（Secret Class / chapter-317）：
        https://cdn.manga18.club/manga/secret-class/chapters/chapter-317/01.jpg
    但章节 slug 五花八门（chapter-311、311、chapter-309-6、114eng…），
    所以这里把所有可能的拼法都列出来，让探测逐个去试。
    """
    slug = manga_slug_from_url(chapter_url)
    if not slug:
        return []
    seg = urllib.parse.urlparse(chapter_url).path.rstrip("/").rsplit("/", 1)[-1]
    if not seg:
        return []
    names = [seg]
    if re.match(r"^[0-9]+(?:[-.][0-9]+)?$", seg):          # 311 / 309-6
        names += [f"chapter-{seg}", f"chap-{seg}"]
    else:                                                   # chapter-311
        tail = re.sub(r"^(?:chapter|chap|ch)[-_]?", "", seg, flags=re.I)
        if tail and tail != seg:
            names.append(tail)

    dirs: List[str] = []
    for base in _image_hosts(chapter_url, cdn):
        for n in names:
            for mid in ("chapters", ""):
                d = f"{base}/manga/{slug}/{mid + '/' if mid else ''}{n}/"
                if d not in dirs:
                    dirs.append(d)
    return dirs


def _iter_chapter_links(html: str):
    """吐出页面里所有「可能是章节链接」的 (href, 可见文字)。

    三种来源都算：<a href>、<option value>、data-href 一类的属性。
    去重放在后面按 URL 做，这里只管把候选找全。
    """
    for m in _ANCHOR_RE.finditer(html):
        hm = re.search(r"""href\s*=\s*["']([^"']+)["']""", m.group(1), re.I)
        if hm:
            yield hm.group(1), m.group(2)
    for m in _OPTION_RE.finditer(html):
        vm = re.search(r"""value\s*=\s*["']([^"']+)["']""", m.group(1), re.I)
        if vm:
            yield vm.group(1), m.group(2)
    for m in _DATA_LINK_RE.finditer(html):
        yield m.group(1), ""


def parse_chapters(html: str, manga_url: str) -> List[Chapter]:
    """从漫画详情页里解析出章节列表（章节链接的 slug 很不规则，一律以页面为准）。"""
    slug = manga_slug_from_url(manga_url)
    if not slug:
        return []
    out: List[Chapter] = []
    seen_url, seen_num = set(), set()

    for raw_href, inner in _iter_chapter_links(html):
        href = absolutize(raw_href, manga_url)
        href, _frag = urllib.parse.urldefrag(href)
        mm = re.search(rf"/{_MANGA_KIND}/([^/?#]+)/([^/?#]+)", href)
        if not mm or mm.group(1) != slug:
            continue
        sub = mm.group(2).strip("/")
        if not sub:
            continue
        if sub in ("chapter", "chap", "read", "download"):
            continue
        if href in seen_url:
            continue

        text = clean_html_text(inner)
        number: Optional[float] = None
        nm = _CH_NUM_RE.search(text)
        if nm:
            try:
                number = float(nm.group(1).replace("-", "."))
            except ValueError:
                number = None
        if number is None:
            nm = _SLUG_NUM_RE.search(sub)
            if nm:
                try:
                    number = float(nm.group(1).replace("-", "."))
                except ValueError:
                    number = None
        if number is None:
            continue

        seen_url.add(href)
        if number in seen_num:
            # 同一章有多个入口（例如英化版），保留先出现的
            continue
        seen_num.add(number)
        # "Read First"/"Read Last"/"18+" 这类按钮/标签文字不该当章节名，改用 Chapter N
        if not text or re.fullmatch(r"(?:read\s*(?:first|last|now)|18\+|raw|eng|chapter)",
                                    text.strip(), re.I):
            text = f"Chapter {fmt_chapter_number(number)}"
        out.append(Chapter(number=number, label=text, url=href, slug=sub))

    out.sort(key=lambda c: c.number)
    return out


_DECLARED_RES = (
    re.compile(r"(?:共|全部|总计|total|all)\s*[:：]?\s*(\d{1,5})\s*"
               r"(?:chapters?|episodes?|话|話|章)", re.I),
    re.compile(r"chapters?\s*[\(（]\s*(\d{1,5})\s*[\)）]", re.I),
    re.compile(r"(\d{1,5})\s*(?:chapters|episodes)\b", re.I),
)


def parse_declared_chapters(html: str) -> int:
    """页面自己写着「共 N 话」时的 N。用来发现「列表只解析出一部分」。"""
    for rx in _DECLARED_RES:
        m = rx.search(html)
        if m:
            try:
                n = int(m.group(1))
            except (TypeError, ValueError):
                continue
            if 0 < n <= 20000:
                return n
    return 0


def parse_manga_title(html: str, fallback: str = "") -> str:
    m = re.search(r"<h1[^>]*>(.*?)</h1>", html, re.I | re.S)
    if m:
        t = clean_html_text(m.group(1))
        if t:
            return t
    m = re.search(r"<meta[^>]+property=[\"']og:title[\"'][^>]+content=[\"']([^\"']+)[\"']", html, re.I)
    if m:
        return clean_html_text(m.group(1))
    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    if m:
        t = clean_html_text(m.group(1))
        t = re.split(r"\s[-|–—]\s", t)[0].strip()
        if t:
            return t
    return fallback or "manga"


def parse_cover(html: str, page_url: str, base: str = "", cdn: str = "") -> str:
    m = re.search(r"<meta[^>]+property=[\"']og:image[\"'][^>]+content=[\"']([^\"']+)[\"']", html, re.I)
    if m:
        return absolutize(m.group(1), page_url)
    for cand in collect_image_candidates(html, page_url, base, cdn):
        if "cover" in cand.lower():
            return cand
    return ""


# --------------------------------------------------------------------------
# 站点 API 封装
# --------------------------------------------------------------------------

@dataclass
class MangaInfo:
    title: str
    url: str
    slug: str
    cover: str = ""
    chapters: List[Chapter] = None  # type: ignore
    # 页面自己声明的总话数（"共 320 话" 这种）。解析到的比它少，说明列表是
    # 分页/懒加载的，得让用户知道，别以为「这本只有 12 话」。
    declared_chapters: int = 0
    # 源站简介（og:description / meta description）；用于控制台漫画预览。
    description: str = ""

    def __post_init__(self) -> None:
        if self.chapters is None:
            self.chapters = []


_SEARCH_PARAMS = ("q", "keyword", "query", "s", "search", "title", "name")


def _search_items_from_json(data, page_url: str = "") -> List[dict]:
    """把接口返回的 JSON 尽量映射成 [{title,url,cover}]。"""
    items: List[dict] = []
    p = urllib.parse.urlparse(page_url or "")
    base = (f"{p.scheme}://{p.netloc}" if p.scheme and p.netloc else BASE).rstrip("/")

    def walk(node):
        if isinstance(node, dict):
            title = None
            for k in ("title", "name", "manga_title", "post_title"):
                if isinstance(node.get(k), str) and node[k].strip():
                    title = node[k].strip()
                    break
            url = None
            for k in ("url", "link", "href", "permalink", "slug", "manga_url"):
                v = node.get(k)
                if isinstance(v, str) and v.strip():
                    url = v.strip()
                    break
            cover = ""
            for k in ("cover", "image", "thumbnail", "thumb", "poster", "cover_url"):
                v = node.get(k)
                if isinstance(v, str) and v.strip():
                    cover = v.strip()
                    break
            if title and url:
                if not url.startswith("http"):
                    if "/" not in url:
                        kind = "manga" if "manga18fx" in base else "manhwa"
                        url = f"{base}/{kind}/{url}"
                    else:
                        url = absolutize(url, page_url)
                items.append({"title": title, "url": absolutize(url, page_url), "cover": absolutize(cover, page_url)})
            for v in node.values():
                walk(v)
        elif isinstance(node, (list, tuple)):
            for v in node:
                walk(v)

    walk(data)
    # 去重
    seen, out = set(), []
    for it in items:
        if it["url"] in seen:
            continue
        seen.add(it["url"])
        out.append(it)
    return out


def _search_items_from_html(html: str, page_url: str) -> List[dict]:
    items, seen = [], set()
    for m in _ANCHOR_RE.finditer(html):
        attrs, inner = m.group(1), m.group(2)
        hm = re.search(r"""href\s*=\s*["']([^"']+)["']""", attrs, re.I)
        if not hm:
            continue
        href = absolutize(hm.group(1), page_url)
        if not re.search(rf"/{_MANGA_KIND}/[^/?#]+/?$", href):
            continue
        # 标题来源优先级：<a title> > <img alt> > 锚文本。
        # 列表页卡片第一个 <a> 常只包着 "18+" 年龄标签，真书名在 <img alt>，
        # 所以要把这类标签文字过滤掉，继续找更可靠的来源。
        def _good_title(s: str) -> str:
            s = clean_html_text(s)
            s = re.sub(r"^\s*chapter\.?\s*\d+\s+", "", s, flags=re.I).strip()
            if not s or re.fullmatch(r"(18\+?|r18|adult|xxx|new|hot|updated)", s, re.I):
                return ""
            return s

        tm = re.search(r"""\btitle\s*=\s*["']([^"']+)["']""", attrs, re.I)
        title = _good_title(tm.group(1)) if tm else ""
        if not title:
            im = re.search(r"""<img[^>]+alt\s*=\s*["']([^"']+)["']""", inner, re.I)
            title = _good_title(im.group(1)) if im else ""
        if not title:
            title = _good_title(inner)
        if not title:
            continue
        if href in seen:
            continue
        seen.add(href)
        img = re.search(r"""<img[^>]+(?:data-src|src)\s*=\s*["']([^"']+)["']""", inner, re.I)
        items.append({
            "title": title,
            "url": href,
            "cover": absolutize(img.group(1), page_url) if img else "",
        })
    return items


class Manga18:
    """面向 manga18.club / manga18fx 及自定义镜像的抓取器。"""

    def __init__(self, client: Optional[Client] = None, log: Optional[Callable[[str], None]] = None,
                 base: str = "", cdn: str = "", kind: str = "", **kw) -> None:
        self.log = log or (lambda msg: None)
        self.base = (base or getattr(client, "base", "") or BASE).rstrip("/")
        self.cdn = (cdn or "").rstrip("/")
        if client is not None and isinstance(client, Client) and not client.base:
            client.base = self.base
        self.kind = (kind or "").strip().lower() or (
            "manga" if "manga18fx" in self.base else "manhwa")
        self.client = client or Client(log=self.log, base=self.base, **kw)

    # -- 搜索 ------------------------------------------------------------
    def search(self, keyword: str, limit: int = 20) -> List[dict]:
        kw = keyword.strip()
        if not kw:
            return []
        q = urllib.parse.quote(kw)

        # 1) JSON 接口
        for p in _SEARCH_PARAMS:
            url = f"{self.base}/search?{p}={q}"
            try:
                body = self.client.get_text(url, referer=self.base + "/")
            except SiteError:
                continue
            data = _try_json(body)
            if data is not None:
                items = _search_items_from_json(data, url)
                if items:
                    return items[:limit]
            else:
                items = _search_items_from_html(body, url)
                if items:
                    return items[:limit]

        # 2) HTML 搜索页兜底
        for path in (f"/search?q={q}", f"/?s={q}", f"/list-manga?q={q}", f"/list-manga?title={q}"):
            try:
                body = self.client.get_text(self.base + path, referer=self.base + "/")
            except SiteError:
                continue
            items = _search_items_from_html(body, self.base + path)
            if items:
                return items[:limit]
        return []

    # -- 漫画信息 / 章节 --------------------------------------------------
    def load_manga(self, url_or_slug: str, with_chapters: bool = True) -> MangaInfo:
        url = self._normalize_manga_url(url_or_slug)
        html = self.client.get_text(url, referer=self.base + "/")
        slug = manga_slug_from_url(url)
        info = MangaInfo(
            title=parse_manga_title(html, fallback=slug),
            url=url,
            slug=slug,
            cover=parse_cover(html, url, self.base, self.cdn),
        )
        if with_chapters:
            info.chapters = parse_chapters(html, url)
            info.declared_chapters = parse_declared_chapters(html)
            info.description = parse_description(html)
        if info.chapters:
            self.log(f"共 {len(info.chapters)} 章："
                     f"第 {fmt_chapter_number(info.chapters[0].number)} ~ "
                     f"{fmt_chapter_number(info.chapters[-1].number)} 章")
            if info.declared_chapters > len(info.chapters):
                self.log(f"  ! 页面写着共 {info.declared_chapters} 话，只解析到 "
                         f"{len(info.chapters)} 话 —— 列表可能是分页/懒加载的，"
                         f"下拉框之外的章节要等站点加载完再解析")
        return info

    def load_manga_by_html(self, html: str, url: str) -> MangaInfo:
        slug = manga_slug_from_url(url)
        return MangaInfo(
            title=parse_manga_title(html, fallback=slug),
            url=url, slug=slug, cover=parse_cover(html, url, self.base, self.cdn),
            chapters=parse_chapters(html, url),
            declared_chapters=parse_declared_chapters(html),
            description=parse_description(html),
        )

    def _normalize_manga_url(self, url_or_slug: str) -> str:
        s = (url_or_slug or "").strip()
        if not s:
            raise SiteError("漫画地址为空")
        if s.startswith("http"):
            return s
        if re.search(rf"/{_MANGA_KIND}/", s):
            return absolutize(s, self.base)
        if is_chapter_url(s):  # 传了章节地址 -> 取漫画地址
            return absolutize(s, self.base)
        # 镜像站（如 manga18fx）自带 /manga/ 路径，沿用它的路径段
        kind = self.kind or ("manga" if "manga18fx" in self.base else "manhwa")
        return f"{self.base}/{kind}/{s.strip('/')}"

    # -- 图片列表 --------------------------------------------------------
    def chapter_images(
        self,
        chapter_url: str,
        dump_dir: Optional[Path] = None,
        always_dump: bool = False,
    ) -> Tuple[List[str], str]:
        """返回 (图片地址列表, 来源说明)。多级回退，尽量不依赖固定选择器。"""
        chapter_url = absolutize(chapter_url, self.base)
        html = self.client.get_text(chapter_url, referer=self.base + "/")
        # 有些镜像/防盗链会把章节请求跳到首页或别的章节；canonical 指向
        # 另一话时直接拒绝，不能把旧章节的图片存成用户选的那一话。
        canon = _canonical_url(html, chapter_url)
        if canon and is_chapter_url(canon) and chapter_url_mismatch(canon, chapter_url):
            raise SiteError(
                f"站点返回的章节与请求不符：请求 {chapter_url}，页面指向 {canon}")

        rep = analyze_candidates(html, chapter_url, self.base, self.cdn)
        imgs = rep["chosen"]
        if rep["b64"]:
            self.log(f"  Base64 内页清单解出 {len(rep['b64'])} 页")
        elif rep["scored"] and len(imgs) != rep["scored"]:
            self.log(f"  候选图片 {rep['scored']} 个，按「目录 + 连续编号」切出正文 {len(imgs)} 页")
        if imgs:
            if always_dump and dump_dir:
                self._dump(dump_dir, chapter_url, html)
            return imgs, ("Base64" if rep["b64"] else "HTML")

        # 内联 JS 里嗅探 AJAX 接口
        cands = _api_candidates(html, chapter_url, self.base)
        for api in cands:
            try:
                body = self.client.get_text(api, referer=chapter_url)
            except SiteError:
                continue
            urls: List[str] = []
            data = _try_json(body)
            if data is not None:
                urls = select_page_images(_score_candidates(
                    _json_image_urls(data, chapter_url, base=self.base, cdn=self.cdn),
                    self.base, self.cdn), chapter_url)
            if not urls:
                urls = collect_image_candidates(body, api, self.base, self.cdn)
            if urls:
                return urls, f"AJAX:{api}"

        # 引用脚本里再找一次
        for m in re.finditer(r"""<script[^>]+src\s*=\s*["']([^"']+)["']""", html, re.I):
            js_url = absolutize(m.group(1), chapter_url)
            if not host_of(js_url).endswith(("manga18.club", "manga18fx.com")):
                continue
            try:
                js = self.client.get_text(js_url, referer=chapter_url)
            except SiteError:
                continue
            for api in _api_candidates(js, chapter_url, self.base):
                try:
                    body = self.client.get_text(api, referer=chapter_url)
                except SiteError:
                    continue
                data = _try_json(body)
                if data is not None:
                    urls = select_page_images(_score_candidates(
                        _json_image_urls(data, chapter_url, base=self.base, cdn=self.cdn),
                        self.base, self.cdn), chapter_url)
                else:
                    urls = collect_image_candidates(body, api, self.base, self.cdn)
                if urls:
                    return urls, f"AJAX(js):{api}"

        # 最后一道保险：按 CDN 的目录规律直接探测页码
        # （页面只提供 Server 2、或改版去掉了 Base64 数组时靠这条路）
        probed = self._probe_cdn_pages(chapter_url)
        if probed:
            return probed, "CDN探测"

        self._dump(dump_dir, chapter_url, html)
        if dump_dir:
            self.log(f"  已导出调试文件到：{dump_dir}")
        raise SiteError(
            "没能解析出本章图片。\n"
            "  可能原因：站点改版 / 该章需要登录 / 网络被拦截（返回的不是真实页面）。\n"
            f"  请确认浏览器里能正常打开：{chapter_url}\n"
            "  可加 --dump-html 导出页面源码，或先用 `probe` 子命令排查。"
        )

    def image_alternates(self, url: str, page_url: str = "") -> List[str]:
        """同一张图在源站/CDN 备用主机上的同路径地址。"""
        p = urllib.parse.urlparse(url or "")
        if not p.path:
            return []
        out: List[str] = []
        for host in _image_hosts(page_url or url, self.cdn):
            cand = urllib.parse.urlunparse((urllib.parse.urlparse(host).scheme or "https",
                                            urllib.parse.urlparse(host).netloc,
                                            p.path, p.params, p.query, ""))
            if cand != url and cand not in out:
                out.append(cand)
        # 页面主机本身也试一次（有时 CDN 拦但源站同路径可出图）
        pb = urllib.parse.urlparse(self.base)
        if pb.netloc and pb.netloc != p.netloc:
            cand = urllib.parse.urlunparse((pb.scheme or "https", pb.netloc,
                                            p.path, p.params, p.query, ""))
            if cand not in out:
                out.append(cand)
        return out

    def _probe_cdn_pages(self, chapter_url: str, max_pages: int = 400) -> List[str]:
        """按 CDN 目录规律探测内页：先确定「目录 + 补零位数 + 扩展名」，再顺序试探。

        连续 3 页探测不到就认为该章结束 —— 容忍个别缺页。
        """
        for d in cdn_dir_candidates(chapter_url, self.cdn):
            for width in (2, 3):
                for ext in ("jpg", "webp", "png"):
                    first = f"{d}{1:0{width}d}.{ext}"
                    if not self.client.exists(first, referer=chapter_url):
                        continue
                    urls = [first]
                    misses = 0
                    for n in range(2, max_pages + 1):
                        u = f"{d}{n:0{width}d}.{ext}"
                        if self.client.exists(u, referer=chapter_url):
                            urls.append(u)
                            misses = 0
                        else:
                            misses += 1
                            if misses >= 3:
                                break
                    if len(urls) >= 2:
                        self.log(f"  按 URL 规律探测到 {len(urls)} 页：{d}")
                        return urls
        return []

    def _dump(self, dump_dir: Optional[Path], chapter_url: str, html: str) -> None:
        if not dump_dir:
            return
        try:
            dump_dir.mkdir(parents=True, exist_ok=True)
            slug = safe_name(chapter_url.rstrip("/").split("/")[-1] or "chapter", "chapter")
            f = dump_dir / (slug + ".html")
            f.write_text(html, encoding="utf-8", errors="replace")
            self.log(f"  已导出调试文件：{f.resolve()}")
        except OSError as e:
            self.log(f"  ! 导出调试文件失败：{e}")


# --------------------------------------------------------------------------
# 下载器
# --------------------------------------------------------------------------

@dataclass
class ChapterResult:
    chapter: Chapter
    ok: int = 0
    fail: int = 0
    total: int = 0
    folder: Optional[Path] = None
    cbz: Optional[Path] = None
    error: str = ""

    @property
    def success(self) -> bool:
        return self.error == "" and self.fail == 0 and self.ok > 0


def _comic_info_xml(series: str, title: str, number: str, pages: int) -> str:
    def esc(s: str) -> str:
        return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))

    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<ComicInfo xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
        'xmlns:xsd="http://www.w3.org/2001/XMLSchema">\n'
        f"  <Series>{esc(series)}</Series>\n"
        f"  <Title>{esc(title)}</Title>\n"
        f"  <Number>{esc(number)}</Number>\n"
        f"  <PageCount>{pages}</PageCount>\n"
        "  <LanguageISO>en</LanguageISO>\n"
        "</ComicInfo>\n"
    )


class Downloader:
    def __init__(
        self,
        scraper: Manga18,
        out_root: Path,
        jobs: int = 5,
        make_cbz: bool = False,
        overwrite: bool = False,
        keep_images: bool = True,
        delay: float = 0.0,
        dump_dir: Optional[Path] = None,
        log: Optional[Callable[[str], None]] = None,
        on_progress: Optional[Callable[[int, int], None]] = None,
    ) -> None:
        self.s = scraper
        self.out_root = Path(out_root)
        self.jobs = max(1, int(jobs))
        self.make_cbz = make_cbz
        self.overwrite = overwrite
        self.keep_images = keep_images
        self.delay = max(0.0, float(delay))
        self.dump_dir = Path(dump_dir) if dump_dir else None
        self.log = log or (lambda msg: None)
        self.on_progress = on_progress or (lambda done, total: None)

    # -- 单章 -------------------------------------------------------------
    def download_chapter(self, manga: MangaInfo, chapter: Chapter, dry_run: bool = False) -> ChapterResult:
        res = ChapterResult(chapter=chapter)
        try:
            imgs, src = self.s.chapter_images(chapter.url, dump_dir=self.dump_dir,
                                              always_dump=self.dump_dir is not None)
        except SiteError as e:
            res.error = str(e)
            return res

        res.total = len(imgs)
        self.log(f"[{chapter.label}] 解析到 {res.total} 页（来源：{src} · {chapter.url}）")
        bad = [u for u in imgs if chapter_url_mismatch(u, chapter.url)]
        if bad:
            res.error = (f"解析出的内页与所选章节不符（{chapter.url}）：{bad[0]}；"
                         "已拒绝下载，避免把别话图片存成这一话")
            self.log(f"  × {res.error}")
            return res
        if dry_run:
            res.ok = res.total
            return res

        folder = self.out_root / safe_name(manga.title) / safe_name(chapter.folder_name)
        res.folder = folder
        folder.mkdir(parents=True, exist_ok=True)

        # 来源映射：换源/URL、页清单变化（例如过滤掉站内杂图后页数变少）、或旧目录
        # 里残留多余/错位图片时，必须清掉旧图重下，否则会继续复用之前存错的页。
        old_meta = read_json_file(folder / SOURCE_META_NAME)
        reason = ""
        if old_meta.get("url") and old_meta.get("url") != chapter.url:
            reason = "来源地址已变"
        else:
            try:
                prev_total = int(old_meta.get("pages_total") or 0)
            except (TypeError, ValueError):
                prev_total = 0
            existing = [p for p in folder.iterdir()
                        if p.is_file() and p.suffix.lower().lstrip(".") in IMG_EXT]
            if existing and prev_total and prev_total != len(imgs):
                reason = f"页清单变化（{prev_total} → {len(imgs)} 页）"
            elif existing and len(existing) > len(imgs):
                reason = f"旧缓存多余图片（{len(existing)} 张，新清单 {len(imgs)} 页）"
            elif any(not p.stem.isdigit() or not (1 <= int(p.stem) <= len(imgs)) for p in existing):
                reason = "旧缓存页码异常"
        if reason:
            self.log(f"  ! 第 {fmt_chapter_number(chapter.number)} 话{reason}，清理旧缓存重下")
            clear_chapter_cache(folder)
        write_json_file(folder / SOURCE_META_NAME, {
            "title": manga.title,
            "manga_url": manga.url,
            "manga_slug": manga.slug,
            "number": chapter.number,
            "label": chapter.label,
            "slug": chapter.slug,
            "url": chapter.url,
            "source_base": getattr(self.s, "base", "") or BASE,
            "pages_total": len(imgs),
            "updated_at": int(time.time()),
        })

        done = 0
        failed: List[str] = []

        def one(idx_url: Tuple[int, str]) -> Tuple[int, bool, str]:
            idx, url = idx_url
            if not self.overwrite:
                for p in folder.glob(f"{idx:03d}.*"):
                    if p.is_file() and p.stat().st_size > 64:
                        return idx, True, "skip"
            try:
                data = self.s.client.get_image(
                    url, referer=chapter.url,
                    alt_urls=self.s.image_alternates(url, chapter.url))
                if not data or len(data) < 64:
                    raise SiteError("内容为空")
                if data[:1] == b"<":
                    raise SiteError("返回的是网页而不是图片（可能被拦截/需要验证）")
                ext = sniff_image_ext(data, url)
                tmp = folder / f".{idx:03d}.part"
                tmp.write_bytes(data)
                final = folder / f"{idx:03d}.{ext}"
                if final.exists():
                    final.unlink()
                tmp.replace(final)
                return idx, True, ""
            except Exception as e:  # noqa: BLE001
                return idx, False, str(e)

        with ThreadPoolExecutor(max_workers=self.jobs) as pool:
            futures = [pool.submit(one, (i + 1, u)) for i, u in enumerate(imgs)]
            for fut in as_completed(futures):
                idx, ok, msg = fut.result()
                done += 1
                if not ok:
                    failed.append(f"第 {idx} 页: {msg}")
                    res.fail += 1
                else:
                    res.ok += 1
                self.on_progress(done, res.total)

        if failed:
            self.log(f"  ! {len(failed)} 页失败：" + "; ".join(failed[:3]) + (" …" if len(failed) > 3 else ""))

        if self.make_cbz and res.ok > 0:
            try:
                res.cbz = self._pack_cbz(manga, chapter, folder)
                self.log(f"  已打包：{res.cbz}")
                if not self.keep_images:
                    for p in sorted(folder.glob("*")):
                        if p.is_file():
                            p.unlink()
                    try:
                        folder.rmdir()
                    except OSError:
                        pass
                    res.folder = None
            except Exception as e:  # noqa: BLE001
                self.log(f"  ! 打包失败：{e}")
        return res

    def _pack_cbz(self, manga: MangaInfo, chapter: Chapter, folder: Path) -> Path:
        files = sorted([p for p in folder.iterdir() if p.is_file() and p.suffix.lower()
                        in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".bmp", ".heic")],
                       key=lambda p: p.name)
        if not files:
            raise SiteError("目录内没有图片，无法打包")
        cbz = folder.parent / (safe_name(chapter.folder_name) + ".cbz")
        with zipfile.ZipFile(cbz, "w", zipfile.ZIP_STORED) as z:
            for i, p in enumerate(files, 1):
                z.write(p, arcname=f"{i:03d}{p.suffix.lower()}")
            z.writestr("ComicInfo.xml", _comic_info_xml(
                manga.title, chapter.label, fmt_chapter_number(chapter.number), len(files)))
        return cbz

    # -- 多章 -------------------------------------------------------------
    def download_chapters(
        self,
        manga: MangaInfo,
        chapters: Sequence[Chapter],
        dry_run: bool = False,
        stop_flag: Optional[Callable[[], bool]] = None,
    ) -> List[ChapterResult]:
        results: List[ChapterResult] = []
        for i, ch in enumerate(chapters, 1):
            if stop_flag and stop_flag():
                self.log("已取消。")
                break
            self.log(f"—— ({i}/{len(chapters)}) {ch.label} ——")
            res = self.download_chapter(manga, ch, dry_run=dry_run)
            results.append(res)
            if res.error:
                self.log(f"  × 跳过：{res.error.splitlines()[0]}")
            elif res.fail:
                self.log(f"  △ 完成，但有 {res.fail} 页失败（重新运行可续传补齐）")
            elif not dry_run:
                self.log(f"  √ 完成 {res.ok} 页")
            if self.delay and i < len(chapters):
                time.sleep(self.delay)
        return results


# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------

def load_config(path: Optional[Path] = None) -> dict:
    p = path or default_config_path()
    if p.is_file():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_config(cfg: dict, path: Optional[Path] = None) -> None:
    p = path or default_config_path()
    try:
        p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def default_out_dir() -> Path:
    for name in ("Downloads", "下载"):
        d = Path.home() / name
        if d.is_dir():
            return d / "Manga18"
    return Path.home() / "Manga18"


# --------------------------------------------------------------------------
# 自检（离线，不发网络请求）
# --------------------------------------------------------------------------

def _selftest() -> int:
    checks = []

    # 图片解析：内联 JS 数组 + 懒加载属性
    html = """
    <html><body>
      <img src="https://cdn.manga18.club/static/logo.png">
      <img src="/new.gif">
      <img class="lazyload" data-src="https://cdn.manga18.club/manga/demo/cover/cover_thumb_2.webp">
      <div class="reader">
        <img data-src="https://cdn.manga18.club/manga/demo/chapter-1/001.jpg">
        <img data-src="https://cdn.manga18.club/manga/demo/chapter-1/002.jpg">
        <img src="//cdn.manga18.club/manga/demo/chapter-1/003.webp">
      </div>
      <script>var chapter_images = ["https:\\/\\/cdn.manga18.club\\/manga\\/demo\\/chapter-1\\/004.jpg"];</script>
    </body></html>
    """
    imgs = extract_images_from_html(html, "https://manga18.club/manhwa/demo/chapter-1")
    checks.append(("内联 JS/懒加载解析", imgs == [
        "https://cdn.manga18.club/manga/demo/chapter-1/001.jpg",
        "https://cdn.manga18.club/manga/demo/chapter-1/002.jpg",
        "https://cdn.manga18.club/manga/demo/chapter-1/003.webp",
        "https://cdn.manga18.club/manga/demo/chapter-1/004.jpg",
    ], imgs))
    # 素材图被过滤
    checks.append(("站点素材图被过滤",
                   not any(("logo" in u) or ("new.gif" in u) or ("/cover/" in u) for u in imgs), imgs))

    # 关键场景：阅读页混入大量「相关漫画」缩略图，必须只切出正文那一组
    page = "https://manga18.club/manhwa/secret-class/chapter-314"
    noisy = ([f"https://cdn.manga18.club/manga/secret-class/chapter-314/{i:03d}.jpg" for i in range(1, 41)]
             + [f"https://cdn.manga18.club/manga/other-{i}/thumb/1.webp" for i in range(1, 171)])
    picked = collect_image_candidates(
        "<html><body>" + "".join(f'<img data-src="{u}">' for u in noisy) + "</body></html>", page)
    checks.append(("从 210 个候选里切出正文 40 页",
                   len(picked) == 40 and picked[0].endswith("001.jpg") and picked[-1].endswith("040.jpg"),
                   f"{len(picked)} 页，首尾：{picked[:1]}...{picked[-1:]}"))

    # 极端情况：杂项缩略图也全挤在同一个目录里（且编号更密集），靠 slug 对上才能赢
    noisy2 = ([f"https://cdn.manga18.club/manga/secret-class/chapter-314/{i:03d}.jpg" for i in range(1, 41)]
              + [f"https://cdn.manga18.club/manga/thumbs/{i:03d}.webp" for i in range(1, 201)])
    picked2 = select_page_images(noisy2, page)
    checks.append(("同目录杂项也能区分开（靠章节地址比对）",
                   len(picked2) == 40 and picked2[0].endswith("001.jpg"), f"{len(picked2)} 页"))

    # 内页是随机文件名时不能乱切
    plain = [f"https://cdn.manga18.club/manga/secret-class/chapter-314/{h}.jpg"
             for h in ("a1b2c3", "d4e5f6", "g7h8i9", "j0k1l2", "m3n4o5")]
    checks.append(("无连续编号时原样返回（不误切）",
                   select_page_images(plain, page) == plain, select_page_images(plain, page)))

    # 本站真实形态：阅读容器是空的，内页地址 Base64 编码在 slides_p_path 数组里
    # 页面同时挂着近 400 张推荐位缩略图，必须靠 Base64 清单才能拿到正确的 27 页
    import base64 as _b64

    def _enc(s: str) -> str:
        return _b64.b64encode(s.encode()).decode()

    real_urls = [f"https://cdn.manga18.club/manga/secret-class/chapters/chapter-317/{i:02d}.jpg"
                 for i in range(1, 28)]
    junk = "".join(
        f'<img class="lazy" data-src="https://cdn.manga18.club/manga/other-{i}/thumb/1.webp">'
        for i in range(1, 380)
    )
    real_html = (
        '<html><body><div class="chapter_boxImages" id="chapter_boxImages"></div>'
        + junk
        + "<script>var slides_page; var slides_p_path = ["
        + ",".join('"' + _enc(u) + '"' for u in real_urls)
        + ",];</script></body></html>"
    )
    got = collect_image_candidates(real_html, "https://manga18.club/manhwa/secret-class/chapter-317")
    checks.append(("Base64 内页清单优先（379 张干扰下仍取到 27 页）",
                   got == real_urls, f"{len(got)} 页，首尾 {got[:1]}…{got[-1:]}"))

    # 反例：普通长字符串不能被误当成 Base64
    noise = ('<script>var abc="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789";'
             'var note="this-is-not-base64-encoded-data-at-all-here";</script>')
    checks.append(("非图片 Base64 不误收", decode_base64_images(noise, page) == [],
                   decode_base64_images(noise, page)))

    # 章节解析：slug 不规则 + 正文带 "Chapter N"
    detail = """
    <h1>Demo Manga</h1>
    <ul>
      <li><a href="/manhwa/demo/chapter-11">Chapter 11</a><span>18/09/26</span></li>
      <li><a href="/manhwa/demo/chap-273">Chapter 273</a></li>
      <li><a href="/manhwa/demo/134">Chapter 134</a></li>
      <li><a href="/manhwa/demo/148-5">Chapter 148.5</a></li>
      <li><a href="/manhwa/demo/114eng">Chapter 114 <img src="/flag/en.png"></a></li>
      <li><a href="/other/x">Other</a></li>
      <li><a href="/manhwa/demo/chapter-11">Chapter 11（重复）</a></li>
    </ul>
    """
    chs = parse_chapters(detail, "https://manga18.club/manhwa/demo")
    nums = [c.number for c in chs]
    checks.append(("章节号解析/排序/去重", nums == [11.0, 114.0, 134.0, 148.5, 273.0], nums))
    checks.append(("章节地址保留原始 slug",
                   [c.slug for c in chs] == ["chapter-11", "114eng", "134", "148-5", "chap-273"],
                   [c.slug for c in chs]))

    # 章节号区间
    spec = parse_chapter_spec("1-3,273", [1.0, 2.0, 3.0, 11.0, 148.5, 273.0])
    checks.append(("区间表达式解析", spec == [1.0, 2.0, 3.0, 273.0], spec))

    # JSON 接口返回的图片
    payload = json.loads('{"status":1,"data":{"images":["a/001.jpg",{"src":"https://cdn.manga18.club/manga/demo/chapter-2/002.png"}]}}')
    ju = _json_image_urls(payload, "https://manga18.club/manhwa/demo/chapter-2")
    checks.append(("JSON 内图片提取", len(ju) == 2, ju))

    # 文件头嗅探
    checks.append(("图片格式嗅探", sniff_image_ext(b"\x89PNG\r\n\x1a\nxx") == "png"
                   and sniff_image_ext(b"\xff\xd8\xff\xe0") == "jpg"
                   and sniff_image_ext(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "webp",
                   sniff_image_ext(b"\xff\xd8\xff\xe0")))

    # 文件名净化
    checks.append(("文件名净化",
                   safe_name('a<b>:"c"/d\\e|f?g*h') == "a_b___c__d_e_f_g_h"
                   and safe_name("  ..  ") == "untitled"
                   and safe_name("con") == "_con",
                   safe_name('a<b>:"c"/d\\e|f?g*h')))

    # 搜索接口 JSON 映射
    items = _search_items_from_json({"status": 1, "data": [
        {"title": "Secret Class", "slug": "secret-class"},
        {"name": "Demo", "url": "https://manga18.club/manhwa/demo", "cover": "/manga/demo/cover/x.webp"},
    ]})
    checks.append(("搜索 JSON 映射", len(items) == 2 and items[0]["url"].endswith("/manhwa/secret-class"), items))

    ok = True
    for name, passed, got in checks:
        print(("  [PASS] " if passed else "  [FAIL] ") + name)
        if not passed:
            ok = False
            print("         实际结果：", got)
    print("\n自检结果：", "全部通过" if ok else "存在失败项")
    return 0 if ok else 1


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _log_factory(quiet: bool) -> Callable[[str], None]:
    lock = threading.Lock()

    def log(msg: str) -> None:
        if quiet:
            return
        with lock:
            print(msg, flush=True)

    return log


def _make_scraper(args, log: Optional[Callable[[str], None]] = None) -> Tuple[Manga18, Callable[[str], None]]:
    cfg = load_config()
    proxy = getattr(args, "proxy", None) or cfg.get("proxy", "") or ""
    cookie = getattr(args, "cookie", None) or cfg.get("cookie", "") or ""
    timeout = getattr(args, "timeout", None) or cfg.get("timeout", 30)
    log = log or _log_factory(bool(getattr(args, "quiet", False)))
    client = Client(
        proxy=proxy, cookie=cookie, timeout=float(timeout),
        img_timeout=float(cfg.get("img_timeout") or 20),
        log=log,
    )
    if proxy:
        log(f"使用代理：{proxy}")
    return Manga18(client=client, log=log), log


class ConsoleProgress:
    """命令行进度条：和普通日志共用同一行输出，避免 \\r 把日志冲乱。"""

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled
        self._dirty = False
        self._lock = threading.Lock()

    def _width(self) -> int:
        try:
            return max(40, min(140, os.get_terminal_size().columns))
        except OSError:
            return 80

    def clear(self) -> None:
        if self._dirty:
            sys.stdout.write("\r" + " " * self._width() + "\r")
            self._dirty = False

    def log(self, msg: str) -> None:
        if not self.enabled:
            return
        with self._lock:
            self.clear()
            print(msg, flush=True)

    def progress(self, done: int, total: int) -> None:
        if not self.enabled:
            return
        with self._lock:
            total = max(1, total)
            w = 22
            if done >= total:
                self.clear()
                sys.stdout.write(f"    [{'#' * w}] {total}/{total} 页 100%\n")
                sys.stdout.flush()
                return
            filled = min(w, int(w * done / total))
            pct = min(100, done * 100 // total)
            sys.stdout.write(f"\r    [{'#' * filled}{'-' * (w - filled)}] {done}/{total} 页 {pct:>3}%")
            sys.stdout.flush()
            self._dirty = True


def _resolve_chapters(args, sc: Manga18, log) -> Tuple[MangaInfo, List[Chapter]]:
    target = args.url.strip()
    if is_chapter_url(target):
        raise SystemExit("这个地址看起来是章节页。请传漫画主页地址（…/manhwa/<slug>），"
                         "再用 --chapters/--all/--latest 选择章节。")
    manga = sc.load_manga(target, with_chapters=True)
    if not manga.chapters:
        raise SystemExit(f"没能从页面上解析出章节列表：{manga.url}\n"
                         f"可先运行：python {Path(sys.argv[0]).name} probe \"{manga.url}\"")
    log(f"《{manga.title}》：{len(manga.chapters)} 章")

    nums = [c.number for c in manga.chapters]
    selected: List[Chapter]
    if args.chapters:
        want = parse_chapter_spec(args.chapters, nums)
        if not want:
            raise SystemExit("--chapters 没有匹配到任何章节，请检查写法（例如 1-10,15）")
        selected = [c for c in manga.chapters if c.number in set(want)]
    elif args.latest:
        selected = manga.chapters[-int(args.latest):]
    elif args.all:
        selected = list(manga.chapters)
    else:
        raise SystemExit("请指定下载范围：--all（全部） / --latest N（最近 N 章） / --chapters 1-10,15")
    return manga, selected


def cmd_search(args) -> int:
    sc, log = _make_scraper(args)
    log(f"搜索：{args.keyword}")
    items = sc.search(args.keyword, limit=args.limit)
    if not items:
        log("没有结果。可尝试：\n"
            "  · 改用英文关键词\n"
            "  · 直接打开站点复制漫画主页地址，用 download 子命令下载\n"
            "  · 确认网络能访问本站（大陆需要代理，加 --proxy）")
        return 1
    print(f"\n找到 {len(items)} 个结果：\n")
    for i, it in enumerate(items, 1):
        print(f"{i:>3}. {it['title']}")
        print(f"     {it['url']}")
    print("\n提示：复制上面的地址即可下载，例如：")
    print(f'  python {Path(sys.argv[0]).name} download "{items[0]["url"]}" --latest 3\n')
    return 0


def cmd_chapters(args) -> int:
    sc, log = _make_scraper(args)
    manga = sc.load_manga(args.url, with_chapters=True)
    if not manga.chapters:
        log("没有解析到章节。请先 probe 排查。")
        return 1
    print(f"\n《{manga.title}》  共 {len(manga.chapters)} 章")
    print(f"地址：{manga.url}\n")
    for c in manga.chapters:
        print(f"  {fmt_chapter_number(c.number):>8}  {c.label:<16} {c.url}")
    return 0


def cmd_probe(args) -> int:
    sc, log = _make_scraper(args)
    dump = Path(args.dump_html or "debug")
    target = args.url.strip()

    manga_url = target if not is_chapter_url(target) else urllib.parse.urljoin(target, f"/manhwa/{manga_slug_from_url(target)}")
    log(f"漫画页：{manga_url}")
    try:
        manga = sc.load_manga(manga_url, with_chapters=True)
        log(f"标题：{manga.title}    章节数：{len(manga.chapters)}    封面：{manga.cover or '-'}")
    except SiteError as e:
        log(f"× 漫画页解析失败：{e}")
        return 1

    sample = target if is_chapter_url(target) else (manga.chapters[-1].url if manga.chapters else "")
    if not sample:
        log("没有可用于测试的章节。")
        return 1

    log(f"\n测试章节：{sample}")
    try:
        html = sc.client.get_text(sample, referer=BASE + "/")
    except SiteError as e:
        log(f"× 章节页抓不下来：{e}")
        log("  → 这基本是网络问题：确认浏览器能打开该页；大陆需要加 --proxy。")
        return 1

    rep = analyze_candidates(html, sample)
    chosen = rep["chosen"]
    chosen_dirs = {_dir_key(u) for u in chosen}
    src = "Base64 内页清单" if rep["b64"] else ("HTML 扫描" if chosen else "无")

    log(f"页面大小：{len(html)} 字符")
    if rep["b64"]:
        log(f"Base64 内页清单：解出 {len(rep['b64'])} 个地址（站点直接声明，最可靠）")
    log(f"HTML 扫描候选：{rep['raw']} 个 → 过滤后 {rep['scored']} 个")
    log(f"最终采用：{len(chosen)} 页（来源：{src}）")

    if not rep["b64"]:
        log("\nHTML 候选按目录分组（图片越多越像正文）：")
        for (netloc, d), items in rep["groups"][:12]:
            nums = sorted({n for _p, _u, n in items if n is not None})
            info = f"编号 {nums[0]}~{nums[-1]}（{len(nums)} 个）" if nums else "无连续编号"
            flag = "  ← 采用" if (netloc, d) in chosen_dirs else ""
            log(f"  {len(items):>4} 张  {netloc}{d}  {info}{flag}")
        if len(rep["groups"]) > 12:
            log(f"  … 另有 {len(rep['groups']) - 12} 个目录，每组都很少")

    if not chosen:
        log("\n× 一张都没匹配上，请看导出的 HTML 排查。")
        sc._dump(dump, sample, html)
        log(f"  调试文件目录：{dump.resolve()}")
        return 1

    log(f"\n√ 采用 {len(chosen)} 页，前 5 条：")
    for u in chosen[:5]:
        log("   " + u)
    if len(chosen) > 5:
        log(f"   … 其余 {len(chosen) - 5} 页省略")

    # probe 默认总是导出页面，方便贴给我看结构
    sc._dump(dump, sample, html)
    log(f"\n页面源码已导出到：{dump.resolve()}")
    log("页数明显不对、或下载报错时，把导出的 html 发我即可精准定位。")
    return 0


def cmd_download(args) -> int:
    cfg = load_config()
    cp = ConsoleProgress(not args.quiet)          # 日志与进度共用一行
    sc, log = _make_scraper(args, log=cp.log)

    manga, chapters = _resolve_chapters(args, sc, log)

    out = Path(args.out).expanduser() if args.out else Path(cfg.get("out_dir") or default_out_dir())
    jobs = int(args.jobs or cfg.get("jobs") or 5)
    make_cbz = bool(args.cbz or (cfg.get("cbz") and not args.no_cbz))
    dump_dir = Path(args.dump_html) if getattr(args, "dump_html", None) else None

    log(f"下载目录：{out}")
    log(f"并发数：{jobs}    打包 CBZ：{'是' if make_cbz else '否'}"
        + ("    [预演模式，不会真正下载]" if args.dry_run else ""))
    total_pages = 0

    dl = Downloader(
        scraper=sc, out_root=out, jobs=jobs, make_cbz=make_cbz,
        overwrite=args.overwrite, keep_images=not args.no_images,
        delay=args.delay, dump_dir=dump_dir, log=log, on_progress=cp.progress,
    )

    t0 = time.time()
    results = dl.download_chapters(manga, chapters, dry_run=args.dry_run)
    pages = sum(r.ok for r in results)
    failed = [r for r in results if r.error or r.fail]

    log("=" * 56)
    log(f"完成：{len(results)} 章，共 {pages} 页，耗时 {time.time() - t0:.1f}s")
    if failed:
        log(f"有问题的章节 {len(failed)} 个：")
        for r in failed:
            log(f"  · {r.chapter.label}：{r.error.splitlines()[0] if r.error else f'{r.fail} 页失败'}")
        log("重新执行同样的命令即可续传补齐（已下载的会自动跳过）。")
    log(f"文件位置：{out.resolve()}")
    if make_cbz:
        log("CBZ 可直接用 CDisplayEx / YACReader / Mobipocket 等漫画阅读器打开。")

    if getattr(args, "translate", False) and not args.dry_run:
        log("\n" + "=" * 56)
        if args.no_images:
            log("已指定 --no-images（打包后删散图），没有图片可翻译，跳过。")
            return 0 if not failed else 2
        try:
            t, ac, client, opt, fonts = _translate_ctx(args, cfg, log)
        except SystemExit as e:
            log(f"翻译已跳过：{e}")
            return 0 if not failed else 2

        alive = [r for r in results if r.folder and r.folder.is_dir() and _has_images(r.folder)]
        log(f"开始翻译 {len(alive)} 章，输出形式：{opt.mode}")
        tr = t.Translator(client, ac, log=log)
        bar = ConsoleProgress(not getattr(args, "quiet", False))
        for r in alive:
            log(f"—— {r.chapter.label} ——")
            _translate_report(t, tr, r.folder, opt, fonts, log, bar)  # type: ignore[arg-type]
        if opt.want_overlay:
            log("中文版在每章目录下的 _zh/ 子目录里。")

    return 0 if not failed else 2


# --------------------------------------------------------------------------
# 翻译（延迟导入：没装 Pillow 或没配接口时，下载功能完全不受影响）
# --------------------------------------------------------------------------

IMG_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".bmp")


def _load_translate():
    try:
        import manga18_translate as t
    except ImportError as e:  # pragma: no cover
        raise SystemExit(f"翻译模块不可用：{e}") from e
    return t


def _add_translate_args(p: argparse.ArgumentParser) -> None:
    """translate 子命令与 download --translate 共用的参数。"""
    p.add_argument("--engine", choices=("vision", "ocr", "paddle", "ppocr", "umi", "local",
                                        "v3"),
                   default=None,
                   help="识别引擎：vision 视觉大模型（默认，要 API Key，按图计费）"
                        "/ ocr 本机识别 + 免费翻译接口（零成本，不用 Key，完全离线）"
                        "/ paddle PaddleOCR-VL 在线版面识别 + 免费翻译（零成本，要 token）"
                        "/ ppocr PP-OCRv6 在线识别 + 免费翻译（零成本，要 token；行级框，"
                        "比 paddle 覆盖更全）"
                        "/ umi Umi-OCR 本机识别 + 免费翻译（零成本，不用 token，"
                        "但要先启动 Umi-OCR 那个程序；多语种库最全）"
                        "/ v3 v3.2 整页流水线（RT-DETR + 双 OCR + SAM/LaMa 字形擦除）")
    p.add_argument("--mode", choices=("overlay", "text", "json", "all"), default=None,
                   help="输出形式：overlay 嵌字回图（默认）/ text 纯译文脚本 / json / all")
    p.add_argument("--style", choices=("auto", "bubble", "box"), default="auto",
                   help="嵌字方式：auto 自动判断（默认）/ bubble 只抹气泡底色 / box 一律加文字框")
    p.add_argument("--provider", help="服务商预设：openai/qwen/zhipu/siliconflow/gemini/ollama")
    p.add_argument("--api-base", help="OpenAI 兼容接口地址，例如 https://api.siliconflow.cn/v1")
    p.add_argument("--api-key", help="接口密钥（也可用环境变量 MANGA18_API_KEY）")
    p.add_argument("--model", help="模型名，例如 qwen-vl-max")
    p.add_argument("--api-proxy", help="调用翻译接口走的代理（默认复用 --proxy）")
    p.add_argument("--api-timeout", type=float,
                   help="调用翻译接口的超时秒数（默认 120，视觉模型出图较慢别调太小）")
    p.add_argument("--workers", type=int, help="并发翻译的页数（默认 3，别开太大以免被限流）")
    p.add_argument("--pages", help="只翻译指定页，例如 1-5,8")
    p.add_argument("--font", help="嵌字用的中文字体文件（默认自动探测系统字体）")
    p.add_argument("--min-font", type=int, default=12, help="最小字号（默认 12）")
    p.add_argument("--max-font", type=int, default=96, help="最大字号（默认 96）")
    p.add_argument("--no-sfx", action="store_true", help="不翻译拟声词（本地引擎下也顺带滤掉画面噪声）")
    p.add_argument("--recheck", action="store_true", help="忽略缓存，全部重新翻译")
    p.add_argument("--pack-cbz", action="store_true", help="把中文版打包成 CBZ")
    p.add_argument("--save-config", action="store_true", help="把接口设置写进配置文件，省得每次输入")
    p.add_argument("--list-providers", action="store_true", help="列出自带的服务商预设后退出")

    # ---- 本地 OCR 引擎（--engine ocr 时生效）----
    g = p.add_argument_group("本地 OCR 引擎（--engine ocr）")
    g.add_argument("--ocr-lang", default=None,
                   help="识别语种：auto（默认，自动判定）/ ch 中英 / en / korean / japan")
    g.add_argument("--ocr-model", default=None, help="直接指定识别模型文件（.onnx）")
    g.add_argument("--ocr-slice-h", type=int, default=None,
                   help="切片高度（默认 1200px；长条漫必须切，否则文字被缩没）")
    g.add_argument("--ocr-slice-overlap", type=int, default=None, help="切片重叠像素（默认 150）")
    g.add_argument("--ocr-min-score", type=float, default=None, help="识别置信度下限（默认 0.5）")
    g.add_argument("--ocr-min-chars", type=int, default=None,
                   help="少于此字符数的检出直接丢（默认 2；--engine paddle 也吃这个开关）")
    g.add_argument("--ocr-gap", type=float, default=None,
                   help="同气泡的行距上限 = 行高 × 该值（默认 0.85，越大越容易把两个气泡并一起）")
    g.add_argument("--ocr-keep-watermark", action="store_true",
                   help="不过滤站点水印文字（--engine paddle 也吃这个开关）")
    g.add_argument("--ocr-watermark", default=None,
                   help="额外要过滤的水印词，逗号分隔（默认已含 MANGA18 等；两个识别引擎通用）")
    g.add_argument("--list-ocr-langs", action="store_true", help="列出可用识别语种后退出")

    # ---- PaddleOCR-VL 在线识别（--engine paddle 时生效）----
    q = p.add_argument_group("PaddleOCR-VL 在线识别（--engine paddle）")
    q.add_argument("--paddle-token", default=None,
                   help="访问令牌（也可用环境变量 PADDLEOCR_TOKEN，或写进配置文件）")
    q.add_argument("--paddle-model", default=None,
                   help="模型名（默认 PaddleOCR-VL-1.6）")
    q.add_argument("--paddle-base", default=None, help="接口地址（默认官方在线服务）")
    q.add_argument("--paddle-wait", type=float, default=None,
                   help="单页最多等多久（默认 300s；实测单页 0.5~223s 都有，网络差就调大）")
    q.add_argument("--paddle-timeout", type=float, default=None,
                   help="单次 HTTP 请求超时秒数（默认 60）")
    q.add_argument("--paddle-image-blocks", action="store_true",
                   help="让模型也去读画面区域里的字（注意：**不提供细框**，框还是整块画面，"
                        "拿去抹字会把画面糊掉。只在排查问题时开）")
    q.add_argument("--paddle-fallback", dest="engine_fallback", action="store_true",
                   default=None,
                   help="主力识别引擎某一页没给文字块时，自动用本地 RapidOCR 补这一页（默认开）")
    q.add_argument("--no-paddle-fallback", dest="engine_fallback", action="store_false",
                   help="关掉兜底：严格只用主力引擎，它给不出字的页就留白")
    q.add_argument("--fallback", dest="engine_fallback", action="store_true",
                   help="同上（通用写法，三个引擎通用）。默认就是开，写上只是为了明确")
    q.add_argument("--no-fallback", dest="engine_fallback", action="store_false",
                   help="同上（通用写法）。关掉兜底后，主力引擎给不出字的页就留白")
    q.add_argument("--probe-paddle", action="store_true", help="试一次在线识别，确认 token 和链路可用后退出")

    # ---- PP-OCRv6 在线识别（--engine ppocr 时生效）----
    # 与 paddle 同一个在线服务、同一个 token；区别是任务类型 ocr（行级框）而不是
    # doc_parsing（版面区域框）。地址/等待/超时/兜底开关都复用上面 paddle 那组。
    r = p.add_argument_group("PP-OCRv6 在线识别（--engine ppocr）")
    r.add_argument("--ppocr-model", default=None,
                   help="模型名（默认 PP-OCRv6；可选 PP-OCRv5 / PP-OCRv5-latin）")
    r.add_argument("--probe-ppocr", action="store_true",
                   help="试一次 PP-OCRv6 在线识别，确认 token 和链路可用后退出")

    # ---- Umi-OCR 本机识别（--engine umi 时生效）----
    # Umi-OCR 是一个要单独启动的本地程序（免费开源、纯离线），自带多语种库，
    # 并在 1224 端口暴露 HTTP 服务。不需要令牌，但需要它正在运行。
    u = p.add_argument_group("Umi-OCR 本机识别（--engine umi）")
    u.add_argument("--umi-url", default=None,
                   help="Umi-OCR 的 HTTP 服务地址（默认 http://127.0.0.1:1224，"
                        "端口在它的「全局设置」里看）")
    u.add_argument("--umi-lang", default=None,
                   help="识别语言/模型。写人话就行：English / 한국어 / 日本語 / 简体中文 / "
                        "en / ko / ja；也可以直接给模型路径 models/config_en.txt。"
                        "不认的写法会报错并列出本机真实可选值（--probe-umi 也能看）")
    u.add_argument("--umi-options", default=None,
                   help='额外参数，JSON 串（例如 \'{"ocr.cls": true}\'）。'
                        "data.format 和 tbpu.parser 由程序钉死，改不动")
    u.add_argument("--umi-slice-h", type=int, default=None,
                   help="长条漫切片高度。**默认 0 = 不切**（实测和切片得到的块数一样，"
                        "但请求少 4 倍、更快）；给正数才切片，那时需要 Pillow 裁图")
    u.add_argument("--probe-umi", action="store_true",
                   help="连一次 Umi-OCR，确认服务在跑并列出它的可选语言后退出")

    # ---- 本地汉化服务（--engine local）----
    lo = p.add_argument_group("本地汉化服务 manga-ocr（--engine local）")
    lo.add_argument("--local-url", default=None,
                    help="服务地址（默认 http://127.0.0.1:8000）。可以指向局域网里另一台机器")
    lo.add_argument("--local-hq", action="store_true",
                    help="极致精度：漫画专用 VLM 逐气泡精识别。一页 2~3 分钟，CPU 上很慢")
    lo.add_argument("--local-hq-wait", type=float, default=None,
                    help="极致精度单页最长等待秒数（默认 900）")
    lo.add_argument("--local-timeout", type=float, default=None,
                    help="单页请求超时秒数（默认 180）")
    lo.add_argument("--local-render", choices=("self", "service"), default=None,
                    help="self=用本项目嵌字（可调字体/风格，默认）；"
                         "service=直接用服务端回填好的图（它的气泡擦除是漫画向调的）")
    lo.add_argument("--local-auth", default=None,
                    help="服务放在带 Basic Auth 的反代后面时填 user:pass")
    lo.add_argument("--probe-local", action="store_true",
                    help="连一次本地服务并真翻一页（含出图），确认整条链路可用后退出")

    # ---- 免费翻译接口链（--engine ocr / paddle / ppocr / umi 时生效）----
    m = p.add_argument_group("免费翻译接口链（--engine ocr / paddle / ppocr / umi）")
    m.add_argument("--mt", default=None,
                   help="接口顺序，逗号分隔。默认 tencent,google,lingva,mymemory,libretranslate")
    m.add_argument("--mt-target", default=None, help="目标语言（默认 zh-CN）")
    m.add_argument("--mt-glossary", default=None,
                   help="术语表文件（JSON 对象，或每行 `原文=译文`），用来锁住人名译法")
    m.add_argument("--mt-timeout", type=float, default=None, help="单个翻译请求超时秒数（默认 12）")
    m.add_argument("--no-mt-probe", action="store_true",
                   help="启动时不逐个探测接口（探测能省掉每页白等超时，建议开着）")
    m.add_argument("--lingva-instance", default=None, help="自建 Lingva 实例地址")
    m.add_argument("--libre-instance", default=None, help="自建 LibreTranslate 地址")
    m.add_argument("--list-mt", action="store_true", help="列出免费翻译接口后退出")
    m.add_argument("--probe-mt", action="store_true", help="逐个试一遍免费接口，看哪个能用后退出")

    # ---- v3.2 流水线（--engine v3 时生效）----
    v3g = p.add_argument_group("v3.2 流水线（--engine v3）")
    v3g.add_argument("--v3-model-dir", default=None,
                     help="v3 模型目录（默认 MANGA_V3_MODEL_DIR 或 src/models/v3）")
    v3g.add_argument("--v3-render", default=None, choices=("v3", "self"),
                     help="v3=流水线字形级擦除+排版（默认）；self=用本项目渲染器")
    v3g.add_argument("--v3-translate", default=None,
                     choices=("auto", "llm", "localmt", "free", "tri"),
                     help="v3 翻译后端：auto 有 LLM 用 LLM 否则本机 NLLB；tri=Tri-1.8B")
    v3g.add_argument("--no-v3-sam", action="store_true", help="关闭 SAM 字形分割")
    v3g.add_argument("--no-v3-lama", action="store_true", help="关闭 LaMa 背景修复")
    v3g.add_argument("--no-v3-ft", action="store_true", help="关闭 Manga-ft 拟声词识别")


def _translate_ctx(args, cfg: dict, log):
    """准备翻译上下文：接口配置 + 客户端 + 字体。返回 (模块, 配置, 客户端, 选项, 字体)。

    engine=ocr / paddle 时不会碰 API Key，client 返回 None ——
    这两条路一个接口密钥都不需要（paddle 要的是识别服务的令牌，不是翻译密钥）。
    """
    t = _load_translate()
    if getattr(args, "list_providers", False):
        print(t.describe_providers())
        raise SystemExit(0)
    if getattr(args, "list_mt", False) or getattr(args, "probe_mt", False):
        import manga18_freetrans as mt
        if getattr(args, "probe_mt", False):
            opt = mt.MtOptions(providers=mt.parse_providers(getattr(args, "mt", None) or ""))
            tr = mt.FreeTranslator(opt, log=print)
            print("逐个试一遍（每家用同一句 hello）：")
            for name, good, detail in tr.probe():
                print(f"  {'√' if good else '×'} {name:<15}{detail[:70]}")
        else:
            print(mt.describe_providers())
        raise SystemExit(0)
    if getattr(args, "list_ocr_langs", False):
        import manga18_ocr as ocr
        print("可用的识别模型（--ocr-lang）：")
        print("  auto      自动判定语种（默认）。拉丁字母/中文用包里自带的中英模型")
        print("  ch        中英混合（自带，不用下载）")
        print("  en        英文（其实就是自带的中英模型，英文够用）")
        for lang, (url, _sha) in ocr.REC_MODELS.items():
            print(f"  {lang:<9} {Path(url).name}（首次使用时自动下载到 models/）")
        print(f"\n模型目录：{ocr.MODEL_DIR}")
        print("自定义模型：--ocr-model <文件路径>")
        raise SystemExit(0)

    engine = ((getattr(args, "engine", None) or cfg.get("translate_engine") or "vision")
              .strip().lower())
    if engine not in ("vision", "ocr", "paddle", "ppocr", "umi", "local", "v3"):
        raise SystemExit(f"不认识的引擎：{engine}"
                         f"（可选 vision / ocr / paddle / ppocr / umi / local / v3）")

    # --probe-paddle：试一次在线识别就退出，省得整章跑一半才发现 token 不对
    if getattr(args, "probe_paddle", False):
        import manga18_paddleocr as pd
        o = pd.PaddleOptions(
            token=getattr(args, "paddle_token", None) or cfg.get("paddle_token") or "",
            model=getattr(args, "paddle_model", None) or cfg.get("paddle_model")
            or pd.DEFAULT_MODEL,
            base_url=getattr(args, "paddle_base", None) or cfg.get("paddle_base")
            or pd.JOB_URL,
            timeout=float(getattr(args, "paddle_timeout", None)
                          or cfg.get("paddle_timeout") or 60.0))
        try:
            print(pd.PaddleEngine(o, log=print).probe())
        except pd.PaddleError as e:
            raise SystemExit(f"用不了：{e}") from e
        raise SystemExit(0)

    # --probe-ppocr：同上，只是换成 PP-OCRv6（行级框那条任务）
    if getattr(args, "probe_ppocr", False):
        import manga18_ppocr as pp
        o = pp.PpOcrOptions(
            token=getattr(args, "paddle_token", None) or cfg.get("paddle_token") or "",
            model=getattr(args, "ppocr_model", None) or cfg.get("ppocr_model")
            or pp.DEFAULT_MODEL,
            base_url=getattr(args, "paddle_base", None) or cfg.get("paddle_base")
            or pp.JOB_URL,
            timeout=float(getattr(args, "paddle_timeout", None)
                          or cfg.get("paddle_timeout") or 60.0))
        try:
            print(pp.PpOcrEngine(o, log=print).probe())
        except pp.PpOcrError as e:
            raise SystemExit(f"用不了：{e}") from e
        raise SystemExit(0)

    # --probe-umi：连一次本机 Umi-OCR。这里最要紧的是把「服务没起来」和
    # 「服务起来了但没装识别插件」这两种情况分开说清楚，所以先把错误原文打出来。
    if getattr(args, "probe_umi", False):
        import manga18_umi as um
        o = um.UmiOptions(url=getattr(args, "umi_url", None) or cfg.get("umi_url")
                          or um.DEFAULT_URL)
        try:
            print(um.UmiEngine(o, log=print).probe())
        except um.UmiError as e:
            raise SystemExit(f"用不了：{e}") from e
        raise SystemExit(0)

    # --probe-local：连一次本地汉化服务，并**真翻一页**。
    # 只 /health 通不够：模型没下载完、字体缺失这些都要到真跑一页才暴露。
    if getattr(args, "probe_local", False):
        import manga_ocr_bridge as br
        o = br.LocalOptions(
            url=getattr(args, "local_url", None) or cfg.get("local_url")
            or br.DEFAULT_URL,
            hq=bool(getattr(args, "local_hq", False)),
            timeout=float(getattr(args, "local_timeout", None) or br.DEFAULT_TIMEOUT),
            auth=getattr(args, "local_auth", None) or "")
        try:
            print(br.LocalEngine(o, log=print).probe())
        except br.BridgeError as e:
            raise SystemExit(f"用不了：{e}") from e
        raise SystemExit(0)

    proxy = (getattr(args, "api_proxy", None) or getattr(args, "proxy", None)
             or cfg.get("api_proxy") or cfg.get("proxy") or "")
    ac = t.load_api_config(cfg, provider=getattr(args, "provider", "") or "", overrides={
        "base": getattr(args, "api_base", None),
        "key": getattr(args, "api_key", None),
        "model": getattr(args, "model", None),
        "timeout": getattr(args, "api_timeout", None),
    })
    ac.proxy = proxy or ""

    client = None
    if engine == "vision":
        client = t.VisionClient(ac, log=log)
        client.check()
        log(f"翻译接口：{ac.endpoint}")
        log(f"翻译模型：{ac.model}")
    elif engine == "paddle":
        import manga18_paddleocr as pd
        import manga18_freetrans as mt
        try:
            names = mt.parse_providers(getattr(args, "mt", None) or "")
        except mt.MtError as e:
            raise SystemExit(str(e)) from e
        model = (getattr(args, "paddle_model", None) or cfg.get("paddle_model")
                 or pd.DEFAULT_MODEL)
        token = (getattr(args, "paddle_token", None) or cfg.get("paddle_token")
                 or os.environ.get(pd.TOKEN_ENV, ""))
        # 提前把 token 说清楚，别让用户跑到第一页才发现没配
        try:
            pd.PaddleEngine(pd.PaddleOptions(token=token, model=model),
                            log=lambda m: None).check_token()
        except pd.PaddleError as e:
            raise SystemExit(
                f"{e}\n"
                "（PaddleOCR-VL 是在线识别服务，比本机识别准但需要联网和令牌。"
                "完全不想用令牌就换 --engine ocr。）") from e
        log(f"识别引擎：PaddleOCR-VL（在线，模型 {model}）")
        log(f"翻译接口链：{' > '.join(names)}")
    elif engine == "ppocr":
        import manga18_ppocr as pp
        import manga18_freetrans as mt
        try:
            names = mt.parse_providers(getattr(args, "mt", None) or "")
        except mt.MtError as e:
            raise SystemExit(str(e)) from e
        model = (getattr(args, "ppocr_model", None) or cfg.get("ppocr_model")
                 or pp.DEFAULT_MODEL)
        token = (getattr(args, "paddle_token", None) or cfg.get("paddle_token")
                 or os.environ.get(pp.TOKEN_ENV, ""))
        try:
            pp.PpOcrEngine(pp.PpOcrOptions(token=token, model=model),
                           log=lambda m: None).check_token()
        except pp.PpOcrError as e:
            raise SystemExit(
                f"{e}\n"
                "（PP-OCRv6 是在线识别服务，比本机识别准但需要联网和令牌。"
                "完全不想用令牌就换 --engine ocr。）") from e
        log(f"识别引擎：PP-OCRv6（在线，模型 {model}）")
        log(f"翻译接口链：{' > '.join(names)}")
    elif engine == "umi":
        import manga18_freetrans as mt
        import manga18_umi as um
        try:
            names = mt.parse_providers(getattr(args, "mt", None) or "")
        except mt.MtError as e:
            raise SystemExit(str(e)) from e
        url = (getattr(args, "umi_url", None) or cfg.get("umi_url")
               or um.DEFAULT_URL)
        # Umi-OCR 的失败模式几乎总是「那个程序没启动」——不是网络也不是令牌。
        # 所以这里先探一次活，把「怎么启动」和「换个引擎也行」直接写给人看。
        try:
            um.UmiEngine(um.UmiOptions(url=url),
                         log=lambda m: None).check_health()
        except um.UmiError as e:
            raise SystemExit(
                f"{e}\n"
                "（Umi-OCR 是跑在本机的独立程序，不需要令牌也不用联网，"
                "但必须先把它启动起来。完全不想装它就用 --engine ocr。）") from e
        lang = (getattr(args, "umi_lang", None) or cfg.get("umi_lang") or "")
        log(f"识别引擎：Umi-OCR（本机服务 {url}"
            + (f"，语言 {lang}" if lang else "") + "）")
        log(f"翻译接口链：{' > '.join(names)}")
    elif engine == "local":
        # 本地汉化服务（manga-ocr）：识别 + 离线翻译 + 回填都在它那边，
        # 所以这条路上**没有**「翻译接口链」可报 —— 别照抄上面几行。
        import manga_ocr_bridge as br
        url = (getattr(args, "local_url", None) or cfg.get("local_url")
               or br.DEFAULT_URL)
        o = br.LocalOptions(
            url=url,
            hq=bool(getattr(args, "local_hq", False)
                    or cfg.get("local_hq", False)),
            timeout=float(getattr(args, "local_timeout", None) or br.DEFAULT_TIMEOUT),
            max_wait=float(getattr(args, "local_hq_wait", None) or br.DEFAULT_MAX_WAIT),
            auth=getattr(args, "local_auth", None) or "")
        try:
            info = br.LocalEngine(o, log=lambda m: None).check()
        except br.BridgeError as e:
            raise SystemExit(
                f"{e}\n"
                "（这条引擎不需要任何密钥、图片不出本机，但必须先启动那个服务。"
                "不想装服务就用 --engine ocr（本机 RapidOCR）"
                "或 --engine paddle（在线，要令牌）。）") from e
        log(f"汉化引擎：manga-ocr 本地服务（{o.normalized_url()}，"
            f"{'极致精度' if o.hq else '标准'}）")
        log(f"  {info}")
    else:
        import manga18_ocr as ocr
        if not ocr.have_engine():
            raise SystemExit(
                "本地 OCR 引擎还没装。装一次以后就完全不花钱了：\n"
                "  .venv/Scripts/python.exe -m pip install "
                "-i https://pypi.tuna.tsinghua.edu.cn/simple rapidocr-onnxruntime\n"
                "（直连 PyPI 会反复断流，务必带国内镜像）\n"
                "也可以继续用视觉模型：去掉 --engine ocr\n"
                "或者用不需要装 Python 包的本机识别：--engine umi"
                "（要先启动 Umi-OCR 那个程序）\n"
                "或者用不需要装东西的在线识别：--engine paddle")
        import manga18_freetrans as mt
        try:
            names = mt.parse_providers(getattr(args, "mt", None) or "")
        except mt.MtError as e:
            raise SystemExit(str(e)) from e
        log(f"识别引擎：本地 RapidOCR（零成本，识别在 CPU 上跑）")
        log(f"翻译接口链：{' > '.join(names)}")
    if proxy:
        log(f"接口代理：{proxy}")

    if getattr(args, "save_config", False):
        cfg["provider"] = getattr(args, "provider", "") or cfg.get("provider", "")
        cfg["api_base"] = ac.base
        cfg["model"] = ac.model
        cfg["translate_engine"] = engine
        # 引擎相关设置一并持久化：只记 translate_engine 会「换了引擎却没有配套参数」，
        # 下次跑就退回默认地址/模型。只写在命令行显式给过的项上（None 不覆盖）。
        for _k in ("paddle_token", "paddle_model", "paddle_base", "ppocr_model",
                   "umi_url", "umi_lang", "umi_options", "umi_slice_h",
                   "local_url", "local_render",
                   "v3_model_dir", "v3_render", "v3_translate"):
            _v = getattr(args, _k, None)
            if _v not in (None, ""):
                cfg[_k] = _v
        if getattr(args, "api_key", None):
            cfg["api_key"] = args.api_key
        save_config(cfg)
        log("接口设置已写入配置文件。")

    def _pick(name, default):
        v = getattr(args, name, None)
        return default if v is None else v

    opt = t.TranslateOptions(
        mode=getattr(args, "mode", None) or cfg.get("translate_mode") or "overlay",
        render=t.RenderOptions(
            style=getattr(args, "style", "auto") or "auto",
            min_font=int(getattr(args, "min_font", 12) or 12),
            max_font=int(getattr(args, "max_font", 96) or 96),
            translate_sfx=not getattr(args, "no_sfx", False),
        ),
        jobs=int(getattr(args, "workers", None) or cfg.get("translate_jobs") or 3),
        overwrite=bool(getattr(args, "recheck", False)),
        pages=getattr(args, "pages", "") or "",
        pack_cbz=bool(getattr(args, "pack_cbz", False)),
        fonts_path=getattr(args, "font", "") or cfg.get("font") or "",
        dry_run=bool(getattr(args, "dry_run", False)),
        engine=engine,
        ocr_lang=_pick("ocr_lang", "auto") or "auto",
        ocr_rec_model=_pick("ocr_model", "") or "",
        ocr_slice_h=int(_pick("ocr_slice_h", 1200)),
        ocr_slice_overlap=int(_pick("ocr_slice_overlap", 150)),
        ocr_min_score=float(_pick("ocr_min_score", 0.5)),
        ocr_min_chars=int(_pick("ocr_min_chars", 2)),
        ocr_gap_ratio=float(_pick("ocr_gap", 0.85)),
        ocr_drop_watermark=not getattr(args, "ocr_keep_watermark", False),
        ocr_extra_watermarks=_pick("ocr_watermark", "") or "",
        # PaddleOCR-VL：token 三级兜底（命令行 > 配置文件 > 环境变量，环境变量在
        # manga18_paddleocr 里兜），模型/地址同理
        paddle_token=(_pick("paddle_token", "") or cfg.get("paddle_token") or ""),
        paddle_model=(_pick("paddle_model", "") or cfg.get("paddle_model")
                      or "PaddleOCR-VL-1.6"),
        paddle_base=(_pick("paddle_base", "") or cfg.get("paddle_base") or ""),
        paddle_wait=float(_pick("paddle_wait", 300.0)),
        paddle_timeout=float(_pick("paddle_timeout", 60.0)),
        paddle_image_blocks=bool(getattr(args, "paddle_image_blocks", False)),
        # 兜底默认开：paddle / ppocr / umi 三个引擎共用这一个开关。没给
        # --no-fallback / --no-paddle-fallback 时一律 True（store_true/store_false
        # 都没传时 args.engine_fallback 是 None，按默认开处理）
        engine_fallback=(True if getattr(args, "engine_fallback", None) is None
                         else bool(getattr(args, "engine_fallback"))),
        # PP-OCRv6：与 paddle 共用 token/地址/超时，只有模型名独立
        ppocr_model=(_pick("ppocr_model", "") or cfg.get("ppocr_model")
                     or "PP-OCRv6"),
        # Umi-OCR：本机 HTTP 服务，不需要 token；地址默认 127.0.0.1:1224。
        # 注意 umi_url 不进 engine_tag（换地址不换缓存键），见 manga18_translate.engine_tag
        umi_url=(_pick("umi_url", "") or cfg.get("umi_url")
                 or "http://127.0.0.1:1224"),
        umi_lang=(_pick("umi_lang", "") or cfg.get("umi_lang") or ""),
        umi_options=(_pick("umi_options", "") or cfg.get("umi_options") or ""),
        # 切片默认 0 = 不切。这里不能用 `or` 串起来 —— 0 是**有效默认值**，
        # 用 `or` 会把它当空值一路吃到别的兜底上（踩过这种坑）。
        umi_slice_h=int(getattr(args, "umi_slice_h", None)
                        if getattr(args, "umi_slice_h", None) is not None
                        else (cfg.get("umi_slice_h") or 0)),
        # 本地汉化服务（manga-ocr）。译文由服务端给，所以这条路上面的 mt_* 都不起作用
        local_url=(_pick("local_url", "") or cfg.get("local_url")
                   or "http://127.0.0.1:8000"),
        local_timeout=float(_pick("local_timeout", 180.0)),
        local_hq=bool(getattr(args, "local_hq", False)
                      or cfg.get("local_hq", False)),
        local_hq_wait=float(_pick("local_hq_wait", 900.0)),
        local_auth=(_pick("local_auth", "") or ""),
        local_render=(_pick("local_render", "self") or "self"),
        mt_providers=_pick("mt", "") or "",
        mt_target=_pick("mt_target", "zh-CN") or "zh-CN",
        mt_glossary=_pick("mt_glossary", "") or "",
        mt_timeout=float(_pick("mt_timeout", 12.0)),
        mt_probe=not getattr(args, "no_mt_probe", False),
        mt_lingva_instance=_pick("lingva_instance", "") or "",
        mt_libre_instance=_pick("libre_instance", "") or "",
        # v3.2 流水线（--engine v3）
        v3_model_dir=_pick("v3_model_dir", "") or "",
        v3_render=_pick("v3_render", "v3") or "v3",
        v3_translate=_pick("v3_translate", "auto") or "auto",
        v3_sam=not getattr(args, "no_v3_sam", False),
        v3_lama=not getattr(args, "no_v3_lama", False),
        v3_ft=not getattr(args, "no_v3_ft", False),
    )

    fonts = None
    if opt.want_overlay and not opt.service_render:
        if not t.have_pillow():
            raise SystemExit(
                "嵌字回图需要 Pillow（把中文画回图上）。二选一：\n"
                "  1) 安装后即可嵌字：  pip install pillow\n"
                "  2) 只要译文脚本：    --mode text\n"
                "（其它功能不受影响，本工具的下载部分仍然是纯标准库。）")
        fonts = t.FontBook(t.find_cjk_font(opt.fonts_path))
        log(f"嵌字字体：{fonts.path}")
    elif opt.service_render:
        # 成品图由服务端回填，本地不需要字体 —— 但打包/写文件仍要 Pillow
        if not t.have_pillow():
            raise SystemExit("打包与写文件需要 Pillow：pip install pillow")
        log("嵌字：由本地服务直接出图（--local-render service）")
    return t, ac, client, opt, fonts


def _has_images(d: Path) -> bool:
    try:
        return any(p.is_file() and p.suffix.lower() in IMG_SUFFIXES
                   for p in d.iterdir() if not p.name.startswith("."))
    except OSError:
        return False


def _collect_chapter_dirs(root: Path, recursive: bool = False) -> List[Path]:
    """把一个路径展开成「含图片的章节目录」列表。"""
    if _has_images(root):
        return [root]
    if not root.is_dir():
        return []
    out: List[Path] = []
    it = root.rglob("*") if recursive else root.iterdir()
    for d in sorted(it):
        if d.is_dir() and d.name != "_zh" and _has_images(d):
            out.append(d)
    return out


def _translate_report(t, tr, folder: Path, opt, fonts, log, bar: "ConsoleProgress") -> Tuple[int, int, str]:
    """翻译一个目录并打印结果。返回 (成功页数, 译文条数, 错误信息)。

    注意：只要有页面失败就返回错误信息 —— 否则接口整个不通时退出码仍是 0，
    脚本化调用会以为成功了，这是实测踩过的坑。
    """
    tr.on_progress = bar.progress
    try:
        rep = tr.translate_folder(folder, opt, fonts=fonts)
    except t.TranslateError as e:
        log(f"  × {e}")
        return 0, 0, str(e)
    if rep.error:
        log(f"  × {rep.error}")
        return 0, 0, rep.error

    cached = sum(1 for p in rep.pages if p.from_cache)
    extra = f"，其中 {cached} 页用了缓存" if cached else ""
    if rep.failed:
        extra += f"，{len(rep.failed)} 页失败"
    log(f"  √ {rep.ok_pages} 页，{rep.blocks} 条译文{extra}")
    for p in rep.failed[:3]:
        log(f"      · 第 {p.index} 页：{p.error.splitlines()[0]}")

    if rep.failed:
        first = rep.failed[0]
        return rep.ok_pages, rep.blocks, (
            f"{len(rep.failed)}/{len(rep.pages)} 页失败，例如第 {first.index} 页："
            f"{first.error.splitlines()[0]}")
    return rep.ok_pages, rep.blocks, ""


def cmd_translate(args) -> int:
    cfg = load_config()
    log = _log_factory(getattr(args, "quiet", False))
    t, ac, client, opt, fonts = _translate_ctx(args, cfg, log)

    target = args.target.strip()
    folders: List[Path] = []

    if re.match(r"^https?://", target, re.I):
        # 网址：定位已下载的章节目录，需要时先补下载
        sc, log = _make_scraper(args, log)
        manga, chapters = _resolve_chapters(args, sc, log)
        out = Path(args.out).expanduser() if args.out else Path(cfg.get("out_dir") or default_out_dir())
        root = out / safe_name(manga.title)

        missing = [ch for ch in chapters if not _has_images(root / safe_name(ch.folder_name))]
        for ch in chapters:
            d = root / safe_name(ch.folder_name)
            if _has_images(d):
                folders.append(d)

        if missing and getattr(args, "download", False):
            log(f"\n有 {len(missing)} 章尚未下载，先下载：")
            dl = Downloader(scraper=sc, out_root=out,
                            jobs=int(args.jobs or cfg.get("jobs") or 5), log=log)
            for ch in missing:
                dl.download_chapter(manga, ch)
            folders = [d for d in (_collect_chapter_dirs(root) or [])]
        elif missing:
            log(f"提示：{len(missing)} 章还没下载，已跳过（加 --download 可以边下边翻）")
        if not folders:
            log("没有可翻译的章节目录。先跑 download，或给 translate 加 --download。")
            return 1
    else:
        p = Path(target).expanduser()
        if not p.exists():
            print(f"[错误] 找不到路径：{p}", file=sys.stderr)
            return 1
        folders = _collect_chapter_dirs(p, recursive=bool(getattr(args, "recursive", False)))
        if not folders:
            log(f"{p} 下没有找到含图片的目录。")
            return 1

    log(f"\n待处理 {len(folders)} 个章节目录    输出形式：{opt.mode}    引擎：{opt.engine}"
        + ("（预演，不调用接口）" if opt.dry_run else ""))

    tr = t.Translator(client, ac, log=log)
    bar = ConsoleProgress(not getattr(args, "quiet", False))
    pages = blocks = 0
    failed: List[Tuple[str, str]] = []

    for i, folder in enumerate(folders, 1):
        log(f"—— ({i}/{len(folders)}) {folder.name} ——")
        ok, n, err = _translate_report(t, tr, folder, opt, fonts, log, bar)
        pages += ok
        blocks += n
        if err:
            failed.append((folder.name, err))

    calls = client.calls if client is not None else (tr._mt.calls if tr._mt is not None else 0)
    log("\n" + "=" * 56)
    log(f"完成：{len(folders) - len(failed)}/{len(folders)} 章，共 {pages} 页，{blocks} 条译文"
        f"，接口调用 {calls} 次")
    if tr._paddle is not None:
        # 在线识别的任务数单独报 —— 它跟免费翻译的调用数是两回事，混在一起看不出来
        log(f"PaddleOCR-VL 识别任务 {tr._paddle.jobs} 个，"
            f"网络等待合计 {tr._paddle.seconds:.0f}s")
    for name, err in failed[:5]:
        log(f"  × {name}：{err.splitlines()[0]}")
    if opt.want_overlay:
        log("中文版在每章目录下的 _zh/ 子目录里，可直接丢给漫画阅读器。")
    if opt.want_text:
        log(f"译文脚本：每章目录下的 {t.TEXT_NAME}")
    if opt.want_json:
        log(f"结构化结果：每章目录下的 {t.JSON_NAME}")
    return 0 if not failed else 2


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="manga18_dl",
        description="manga18.club 漫画下载 / 离线缓存工具（纯标准库，无需安装依赖）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python manga18_dl.py search \"secret class\"\n"
            "  python manga18_dl.py chapters https://manga18.club/manhwa/secret-class\n"
            "  python manga18_dl.py download https://manga18.club/manhwa/secret-class --latest 5 --cbz\n"
            "  python manga18_dl.py download https://manga18.club/manhwa/secret-class --chapters 1-20\n"
            "  python manga18_dl.py download <url> --latest 5 --translate --provider qwen --api-key sk-x\n"
            "  python manga18_dl.py translate <url> --latest 5 --download\n"
            "  python manga18_dl.py translate \"D:/Downloads/Manga18/Secret Class/Chapter 317\"\n"
            "  python manga18_dl.py probe https://manga18.club/manhwa/secret-class\n"
            "\n图形界面：python manga18_gui.py\n"
        ),
    )
    p.add_argument("--proxy", help="HTTP/HTTPS 代理，例如 http://127.0.0.1:7890（大陆访问本站建议设置）")
    p.add_argument("--cookie", help="自定义 Cookie（部分章节需要登录/人机校验时使用）")
    p.add_argument("--timeout", type=float, help="单次请求超时秒数（默认 30）")
    p.add_argument("-q", "--quiet", action="store_true", help="安静模式")

    sub = p.add_subparsers(dest="cmd", required=True)

    s1 = sub.add_parser("search", help="按关键词搜索漫画")
    s1.add_argument("keyword")
    s1.add_argument("--limit", type=int, default=20)
    s1.set_defaults(func=cmd_search)

    s2 = sub.add_parser("chapters", help="列出某本漫画的章节目录")
    s2.add_argument("url", help="漫画主页地址，或 slug")
    s2.set_defaults(func=cmd_chapters)

    s3 = sub.add_parser("download", help="下载章节")
    s3.add_argument("url", help="漫画主页地址，或 slug")
    g = s3.add_mutually_exclusive_group(required=True)
    g.add_argument("--all", action="store_true", help="下载全部章节")
    g.add_argument("--latest", type=int, metavar="N", help="只下载最近 N 章")
    g.add_argument("--chapters", metavar="SPEC", help="指定章节，例如 1-10,15,20.5")
    s3.add_argument("-o", "--out", help="输出目录（默认 用户目录/Downloads/Manga18）")
    s3.add_argument("-j", "--jobs", type=int, help="并发下载线程数（默认 5，别开太大）")
    s3.add_argument("--cbz", action="store_true", help="打包成 CBZ")
    s3.add_argument("--no-images", action="store_true", help="打包 CBZ 后删除散图（需配合 --cbz）")
    s3.add_argument("--overwrite", action="store_true", help="覆盖已存在的文件（默认跳过续传）")
    s3.add_argument("--delay", type=float, default=1.0, help="每章之间的间隔秒数（默认 1.0，礼貌抓取）")
    s3.add_argument("--dry-run", action="store_true", help="只统计不下载")
    s3.add_argument("--dump-html", metavar="DIR", help="把每章的页面源码导出到该目录，便于排查")
    s3.add_argument("--translate", action="store_true", help="下载完成后顺带翻译成中文（见 translate 子命令）")
    _add_translate_args(s3)
    s3.set_defaults(func=cmd_download)

    s4 = sub.add_parser("probe", help="排查图片解析问题（会导出调试 HTML）")
    s4.add_argument("url", help="漫画主页或章节地址")
    s4.add_argument("--dump-html", metavar="DIR", help="调试文件输出目录（默认 ./debug）")
    s4.set_defaults(func=cmd_probe)

    s5 = sub.add_parser(
        "translate", help="把漫画识别并翻译成中文（默认嵌字回图，输出到各章 _zh/ 目录）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  # 【零成本】本地识别 + 免费翻译接口，不用 Key、不按图计费\n"
            "  python manga18_dl.py translate <漫画地址> --latest 5 --engine ocr\n"
            "\n"
            "  # 先看看这台机器上哪个免费接口能用\n"
            "  python manga18_dl.py translate x --probe-mt\n"
            "\n"
            "  # 【质量优先】走视觉大模型，要 Key、按图计费\n"
            "  python manga18_dl.py translate <漫画地址> --latest 5 --provider qwen --api-key sk-xxx\n"
            "\n"
            "  # 边下边翻\n"
            "  python manga18_dl.py translate <漫画地址> --latest 5 --download --engine ocr\n"
            "\n"
            "  # 翻译本地目录（不联网下载，只要已下载的图片）\n"
            "  python manga18_dl.py translate \"D:/Downloads/Manga18/Secret Class/Chapter 317\"\n"
            "\n"
            "  # 只要译文脚本，不需要 Pillow\n"
            "  python manga18_dl.py translate <目录> --mode text --recursive\n"
            "\n"
            "  # 锁住人名译法（术语表每行 `原文=译文`）\n"
            "  python manga18_dl.py translate <目录> --engine ocr --mt-glossary names.txt\n"
            "\n"
            "  # 看看哪些服务商可以直接用\n"
            "  python manga18_dl.py translate x --list-providers\n"
        ),
    )
    s5.add_argument("target", help="漫画主页地址，或本地章节目录 / 漫画目录")
    s5.add_argument("-o", "--out", help="下载目录（配合网址使用时，用来定位已下载的章节）")
    s5.add_argument("-j", "--jobs", type=int, help="补齐缺失章节时的并发下载数")
    s5.add_argument("--download", action="store_true", help="缺失的章节先下载再翻译")
    s5.add_argument("--recursive", action="store_true", help="本地目录时递归查找子目录")
    _add_translate_args(s5)
    s5.set_defaults(func=cmd_translate)

    sub.add_parser("selftest", help="运行内置离线自检").set_defaults(func=lambda a: _selftest())
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except SiteError as e:
        print(f"\n[错误] {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n已中断。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
