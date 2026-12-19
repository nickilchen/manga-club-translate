#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键汉化流水线：选漫画 → 选话 → 直接出成品。

这个模块补的是原项目里最缺的一环：**「我想看这本，第 3 到第 8 话，中文的」**
这句话原来要分三步做（搜 → 勾章节 → 下载 → 再点翻译），而且产物散在各章的
`_zh/` 子目录里，得自己一话一话点开看。

现在的形状：

    pipeline.search("secret class")        # 从站上把漫画列出来
    pipeline.chapters(url)                 # 选中一本，拿到话目录
    pipeline.pick(info, "3-8")             # 选中具体的话
    report = pipeline.run(info, picked)    # 下载 → 识别 → 翻译 → 嵌字 → 出成品

产物（`中文版/` 就是「直接输出」的那份）：

    <输出目录>/<漫画名>/
    ├── Chapter 3/001.jpg …            # 原图（可关掉，只留成品）
    ├── Chapter 3/_zh/001.jpg …        # 中文版散图
    ├── 中文版/
    │   ├── Chapter 3.cbz              # 单话成品
    │   ├── Chapter 4.cbz
    │   └── <漫画名> 合集.cbz           # 选中各话合成的合集（可选）
    └── 汉化报告.json                   # 每话的页数/条数/失败项

为什么目录结构沿用 `<漫画名>/Chapter N/`：下载器本来就是这么存的，改布局等于让
断点续传全部失效（已经下过的会被当成没下过，整本重下）。所以「成品」是**另外**
收进 `中文版/` 的，原目录一个字不动。
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import threading
import unicodedata
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

import manga18_dl as core          # noqa: E402
import manga18_translate as tr     # noqa: E402

PIPELINE_VERSION = "1.0"
DONE_DIR = "中文版"                 # 成品目录名
REPORT_NAME = "汉化报告.json"

IMG_EXTS = tr.IMG_EXTS


# --------------------------------------------------------------------------
# 列表页缓存 + 限频
# --------------------------------------------------------------------------
# 为什么要有这一层：翻页按钮一点就是一次上游请求，而 browse 原来每翻一页要
# 依次试 4 个路径 —— 等于 4 个请求。真人连翻十页就是 40 个请求砸到站点上，
# 这不是「快」，是找封。三条约束：
#
#   1. 同一页 10 分钟内只打一次上游（缓存命中连限频额度都不消耗）；
#   2. 全局串行 + 最小间隔 1.5 秒，连点也串成一条线；
#   3. 记住哪个路径能出列表，后续页直接走它（4 次 → 1 次）。
#
# 缓存放在进程内、按 (站点, 页码) 做键，换 MANGA_BASE 不会串味。

BROWSE_TTL = 600.0        # 秒
BROWSE_MIN_GAP = 1.5      # 秒，两次上游列表请求之间的最小间隔
BROWSE_MAX_ITEMS = 128    # 缓存条目上限


class TTLCache:
    """带 TTL 的进程内缓存 + 可选节流。fetch() 保证同一个键只真正取一次。"""

    def __init__(self, ttl: float = BROWSE_TTL, gap: float = BROWSE_MIN_GAP) -> None:
        self.ttl = ttl
        self.gap = gap
        # 必须是可重入锁：fetch() 持锁期间会调 fn()，而 fn 里（_fetch_list）
        # 还要调 known_path()/remember_path() —— 用普通 Lock 会自己把自己锁死。
        self._lock = threading.RLock()
        self._last = 0.0
        self._cache: Dict[str, Tuple[float, List[dict]]] = {}
        self._path: Dict[str, str] = {}

    # -- 缓存 ----------------------------------------------------------
    def peek(self, key: str) -> Optional[List[dict]]:
        with self._lock:
            hit = self._cache.get(key)
            if hit and time.time() - hit[0] < self.ttl:
                return hit[1]
        return None

    def fetch(self, key: str, fn: Callable[[], List[dict]]) -> Tuple[List[dict], bool]:
        """返回 (结果, 是否来自缓存)。fn 在锁内调用，天然串行。"""
        hit = self.peek(key)
        if hit is not None:
            return hit, True
        with self._lock:
            hit = self._cache.get(key)      # 等锁这段时间别人可能已经拉回来了
            if hit and time.time() - hit[0] < self.ttl:
                return hit[1], True
            wait = self.gap - (time.time() - self._last)
            if wait > 0:
                time.sleep(wait)
            try:
                val = fn()
            finally:
                self._last = time.time()
            self._cache[key] = (time.time(), val)
            if len(self._cache) > BROWSE_MAX_ITEMS:
                for k in sorted(self._cache, key=lambda k: self._cache[k][0])[:64]:
                    self._cache.pop(k, None)
            return val, False

    # -- 记住可用路径 ---------------------------------------------------
    def known_path(self, base: str) -> str:
        with self._lock:
            return self._path.get(base, "")

    def remember_path(self, base: str, path: str) -> None:
        with self._lock:
            self._path[base] = path

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()
            self._path.clear()


BROWSE = TTLCache()
# 同一本漫画的章节列表 5 分钟内不重复拉：反复点同一本不该反复打站点
CHAPTERS = TTLCache(ttl=300.0, gap=0.0)


# --------------------------------------------------------------------------
# 参数与结果
# --------------------------------------------------------------------------

@dataclass
class PipelineOptions:
    """一次流水线任务的全部设置。默认值 = 最常见的那条路（本地服务 + 出合集）。"""

    out_dir: Path = field(default_factory=lambda: core.default_out_dir())
    chapters: str = ""              # "3-8,12,15-"；空 = 用调用方传进来的那些话
    engine: str = "localmt"         # localmt(完整离线) / local / vision / ocr / paddle / ppocr / umi
    mode: str = "overlay"           # overlay | text | json | all
    pages: str = ""                 # 只翻某几页，例如 "1-5,8"

    dl_jobs: int = 5                # 下载并发
    tr_jobs: int = 3                # 翻译并发
    proxy: str = ""
    cookie: str = ""
    timeout: float = 30.0
    # 源站（为空时回落到 core 当前激活源）
    source_id: str = ""
    source_name: str = ""
    source_base: str = ""
    source_cdn: str = ""
    source_kind: str = ""

    pack_cbz: bool = True           # 每话出一个 CBZ
    merge: bool = True              # 再合成一本合集
    keep_images: bool = True        # 保留原图（关掉只留 _zh 和成品）
    overwrite: bool = False         # 重下重翻
    no_sfx: bool = False            # 不翻拟声词
    font: str = ""                  # 指定中文字体

    # -- local 引擎（manga-ocr 本地服务）--
    local_url: str = "http://127.0.0.1:8000"
    local_hq: bool = False
    local_render: str = "self"      # self | service
    ocr_lang: str = "auto"          # auto / ko / ja / zh / en；韩漫建议直接写 ko

    # -- vision 引擎 --
    provider: str = ""
    api_base: str = ""
    api_key: str = ""
    model: str = ""
    api_proxy: str = ""

    # -- llm 引擎（本地 OCR + 大模型翻译）--
    llm_provider: str = ""
    llm_base: str = ""
    llm_key: str = ""
    llm_model: str = ""
    llm_temperature: float = 0.3
    llm_batch: int = 24
    llm_glossary: str = ""
    llm_context: int = 8
    llm_hq: bool = False             # 最高准确率：VLM 识别 + LLM 翻译

    # -- v3.2 流水线（engine=v3）--
    v3_model_dir: str = ""           # 模型目录（默认 MANGA_V3_MODEL_DIR 或 models/v3）
    v3_render: str = "v3"            # v3 字形级擦除+排版 | self 本项目渲染器
    v3_sam: bool = True
    v3_lama: bool = True
    v3_ft: bool = True
    v3_translate: str = "auto"       # auto | llm | localmt | free | tri

    dry_run: bool = False           # 只列计划，不下载不翻译

    def out_root(self, title: str) -> Path:
        return Path(self.out_dir).expanduser() / core.safe_name(title)


@dataclass
class ChapterOutcome:
    chapter: core.Chapter
    pages: int = 0
    blocks: int = 0
    downloaded: int = 0
    skipped_pages: int = 0
    from_cache: bool = False       # 成品已存在、整话跳过（断点续传）
    error: str = ""
    warning: str = ""              # 部分下载/翻译失败但仍有可用产物
    cbz: Optional[Path] = None
    seconds: float = 0.0

    @property
    def ok(self) -> bool:
        return not self.error

    def as_dict(self) -> dict:
        return {
            "chapter": core.fmt_chapter_number(self.chapter.number),
            "label": self.chapter.label,
            "pages": self.pages,
            "blocks": self.blocks,
            "downloaded": self.downloaded,
            "from_cache": self.from_cache,
            "error": self.error,
            "warning": self.warning,
            "cbz": str(self.cbz) if self.cbz else "",
            "seconds": round(self.seconds, 1),
        }


@dataclass
class PipelineReport:
    manga: str = ""
    url: str = ""
    out_dir: Optional[Path] = None
    outcomes: List[ChapterOutcome] = field(default_factory=list)
    merged_cbz: Optional[Path] = None
    engine: str = ""
    source_id: str = ""
    source_base: str = ""
    seconds: float = 0.0
    stopped: bool = False

    @property
    def ok_chapters(self) -> List[ChapterOutcome]:
        return [o for o in self.outcomes if o.ok]

    @property
    def failed_chapters(self) -> List[ChapterOutcome]:
        return [o for o in self.outcomes if not o.ok]

    @property
    def pages(self) -> int:
        return sum(o.pages for o in self.outcomes)

    @property
    def blocks(self) -> int:
        return sum(o.blocks for o in self.outcomes)

    def summary(self) -> str:
        bits = [f"{len(self.ok_chapters)}/{len(self.outcomes)} 话成功",
                f"{self.pages} 页", f"{self.blocks} 条译文"]
        cached = sum(1 for o in self.outcomes if o.from_cache)
        if cached:
            bits.append(f"跳过 {cached} 话（成品已存在）")
        if self.merged_cbz:
            bits.append(f"合集：{self.merged_cbz.name}")
        if self.failed_chapters:
            bits.append("失败：" + "、".join(
                core.fmt_chapter_number(o.chapter.number) for o in self.failed_chapters[:6]))
        warned = [o for o in self.outcomes if o.ok and o.warning]
        if warned:
            bits.append("部分完成：" + "、".join(
                core.fmt_chapter_number(o.chapter.number) for o in warned[:6]))
        return "，".join(bits)

    def as_dict(self) -> dict:
        return {
            "version": PIPELINE_VERSION,
            "manga": self.manga,
            "url": self.url,
            "engine": self.engine,
            "source_id": self.source_id,
            "source_base": self.source_base,
            "out_dir": str(self.out_dir or ""),
            "seconds": round(self.seconds, 1),
            "stopped": self.stopped,
            "pages": self.pages,
            "blocks": self.blocks,
            "merged_cbz": str(self.merged_cbz) if self.merged_cbz else "",
            "chapters": [o.as_dict() for o in self.outcomes],
        }

    def write(self, path: Optional[Path] = None) -> Optional[Path]:
        if self.out_dir is None:
            return None
        dst = path or (Path(self.out_dir) / REPORT_NAME)
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(json.dumps(self.as_dict(), ensure_ascii=False, indent=2),
                           encoding="utf-8")
            return dst
        except OSError:
            return None


# --------------------------------------------------------------------------
# 流水线
# --------------------------------------------------------------------------

class Pipeline:
    """把「下载器」和「翻译器」串成一条线，并负责出成品。"""

    def __init__(self, opt: Optional[PipelineOptions] = None,
                 log: Optional[Callable[[str], None]] = None,
                 on_progress: Optional[Callable[[str, int, int], None]] = None,
                 stop_flag: Optional[Callable[[], bool]] = None) -> None:
        self.opt = opt or PipelineOptions()
        self.log = log or (lambda m: None)
        self.on_progress = on_progress or (lambda stage, d, t: None)
        self.stop_flag = stop_flag or (lambda: False)
        self._scraper: Optional[core.Manga18] = None
        self._translator: Optional[tr.Translator] = None
        self._fonts = None

    # -- 装配 ------------------------------------------------------------
    def source_base(self) -> str:
        return (self.opt.source_base or core.BASE).rstrip("/")

    def scraper(self) -> core.Manga18:
        if self._scraper is None:
            self._scraper = core.Manga18(
                proxy=self.opt.proxy, cookie=self.opt.cookie,
                timeout=self.opt.timeout, log=self.log,
                base=self.source_base(),
                cdn=self.opt.source_cdn or (core.CDN if not self.opt.source_base else ""),
                kind=self.opt.source_kind or "")
        return self._scraper

    def translator(self) -> tr.Translator:
        """按引擎装配。local 那条路不需要任何密钥，所以 client 可以是 None。"""
        if self._translator is not None:
            return self._translator
        eng = (self.opt.engine or "local").lower()
        cfg = tr.load_api_config(
            {"provider": self.opt.provider, "api_base": self.opt.api_base,
             "model": self.opt.model, "api_key": self.opt.api_key},
            provider=self.opt.provider,
            overrides={"base": self.opt.api_base or None,
                       "key": self.opt.api_key or None,
                       "model": self.opt.model or None})
        cfg.proxy = self.opt.api_proxy or self.opt.proxy
        client = None
        if eng == "vision":
            client = tr.VisionClient(cfg, log=self.log)
            client.check()          # 缺密钥当场说，别等第一页跑完才报
        self._translator = tr.Translator(
            client, cfg, log=self.log,
            on_progress=lambda d, t: self.on_progress("翻译", d, t),
            stop_flag=self.stop_flag)
        return self._translator

    def fonts(self):
        if self._fonts is None:
            self._fonts = tr.FontBook(self.opt.font or tr.find_cjk_font())
            self.log(f"嵌字字体：{self._fonts.path}")
        return self._fonts

    def translate_options(self) -> tr.TranslateOptions:
        o = self.opt
        return tr.TranslateOptions(
            mode=o.mode,
            save_text=True,                  # 汉化同时产出可下载的 TXT 译文
            render=tr.RenderOptions(translate_sfx=not o.no_sfx),
            jobs=max(1, int(o.tr_jobs)),
            overwrite=bool(o.overwrite),
            pages=o.pages or "",
            pack_cbz=False,                 # 打包由本模块统一做（要收进 中文版/）
            fonts_path=o.font or "",
            engine=(o.engine or "local").lower(),
            local_url=o.local_url,
            local_hq=bool(o.local_hq),
            local_render=o.local_render or "self",
            ocr_lang=o.ocr_lang or "auto",
            llm_provider=o.llm_provider or "",
            llm_base=o.llm_base or "",
            llm_key=o.llm_key or "",
            llm_model=o.llm_model or "",
            llm_temperature=float(o.llm_temperature or 0.3),
            llm_batch=int(o.llm_batch or 24),
            llm_glossary=o.llm_glossary or "",
            llm_context=int(o.llm_context or 8),
            llm_hq=bool(o.llm_hq),
            v3_model_dir=o.v3_model_dir or "",
            v3_render=o.v3_render or "v3",
            v3_sam=bool(o.v3_sam),
            v3_lama=bool(o.v3_lama),
            v3_ft=bool(o.v3_ft),
            v3_translate=o.v3_translate or "auto",
        )

    # -- 选漫画 ----------------------------------------------------------
    def search(self, keyword: str, limit: int = 30) -> List[dict]:
        """关键词搜索。返回 [{title, url, cover}]。"""
        self.log(f"搜索：{keyword}")
        items = self.scraper().search(keyword, limit=limit)
        self.log(f"  命中 {len(items)} 本")
        return items

    def browse(self, page: int = 1) -> List[dict]:
        """翻站上的漫画列表（不输关键词也能挑）。返回 [{title, url, cover}]。"""
        return self.browse_page(page)["items"]

    def browse_page(self, page: int = 1) -> dict:
        """翻页版：多给前端 `cached` / `has_more` / `page` 三个字段。

        站点栏目名各版本不一样，所以按几个常见路径逐个试，**试不通就明说**，
        不要假装空列表是「没有漫画」。真正稳定的入口永远是搜索和直接粘地址。
        上一页能出列表的路径会被记住，后面翻页直接命中，不再每次试四个。
        """
        page = max(1, int(page or 1))
        base = self.source_base()
        # 凭证参与缓存键：换 Cookie/代理后必须重新打站点，不能命中之前
        # 无凭证时缓存的空列表（否则填了凭证还是"这页是缓存"，永远拉不到真站）
        cred = f"{self.opt.cookie or ''}|{self.opt.proxy or ''}"
        key = f"{base}|{page}|{hash(cred)}"
        items, cached = BROWSE.fetch(key, lambda: self._fetch_list(page))
        if cached:
            self.log(f"列表第 {page} 页：用缓存（{len(items)} 本，不打站点）")
        return {"items": items, "page": page, "cached": cached,
                "has_more": bool(items)}

    def _fetch_list(self, page: int) -> List[dict]:
        s = self.scraper()
        base = self.source_base()
        # 真站用 /manhwa；manga18fx 等镜像用 /hot-manga、/manga-genre/manhwa、/manga
        paths = ["/list-manga", "/manga-list", "/manhwa", "/hot-manga",
                 "/manga-genre/manhwa", "/manga", "/"]
        if page > 1:
            paths = [f"{p}/page/{page}" if p != "/" else f"/page/{page}" for p in paths]
        known = BROWSE.known_path(base)
        if known:
            paths.sort(key=lambda p: 0 if p == known else 1)
        for p in paths:
            url = base + p
            try:
                html = s.client.get_text(url, referer=base + "/")
            except Exception:  # noqa: BLE001
                continue
            items = core._search_items_from_html(html, url)
            if items:
                BROWSE.remember_path(base, p)
                self.log(f"列表页 {p}：{len(items)} 本")
                return items
        self.log("列表页解析不出来（站点改版或被人机校验挡住）。"
                 "改用关键词搜索，或直接粘贴漫画主页地址。")
        return []

    def chapters(self, url_or_slug: str) -> core.MangaInfo:
        cred = f"{self.opt.cookie or ''}|{self.opt.proxy or ''}"
        key = f"{self.source_base()}|{url_or_slug}|{hash(cred)}"
        info, cached = CHAPTERS.fetch(
            key, lambda: self._load_manga(url_or_slug))
        if cached:
            self.log(f"《{info.title}》章节：用缓存（{len(info.chapters)} 话，不打站点）")
        return info

    def _load_manga(self, url_or_slug: str) -> core.MangaInfo:
        info = self.scraper().load_manga(url_or_slug, with_chapters=True)
        if not info.chapters:
            raise core.SiteError(
                f"没解析到章节：{url_or_slug}\n"
                "  常见原因：地址不是漫画主页 / 站点要求人机校验（换代理或填 Cookie）")
        self.log(f"《{info.title}》共 {len(info.chapters)} 话")
        return info

    # -- 选话 ------------------------------------------------------------
    def pick(self, info: core.MangaInfo, spec: str = "") -> List[core.Chapter]:
        """按 "3-8,12" 挑话；spec 为空就是全部。返回**按话号升序**的列表。"""
        chapters = list(info.chapters or [])
        spec = (spec or self.opt.chapters or "").strip()
        if not spec:
            picked = chapters
        else:
            nums = set(core.parse_chapter_spec(spec, [c.number for c in chapters]))
            picked = [c for c in chapters if c.number in nums]
            if not picked:
                avail = ", ".join(core.fmt_chapter_number(c.number) for c in chapters[:8])
                raise ValueError(
                    f"章节范围 {spec!r} 一话都没选中。这本可用的有：{avail} …")
        picked.sort(key=lambda c: c.number)
        return picked

    # -- 跑 --------------------------------------------------------------
    def run(self, info: core.MangaInfo, chapters: Sequence[core.Chapter]) -> PipelineReport:
        t0 = time.time()
        o = self.opt
        root = o.out_root(info.title)
        rep = PipelineReport(manga=info.title, url=info.url, out_dir=root,
                             engine=(o.engine or "local").lower(),
                             source_id=o.source_id or "",
                             source_base=self.source_base())
        done_dir = root / DONE_DIR

        if not chapters:
            rep.stopped = True
            self.log("没有选中任何话，什么都没做。")
            return rep

        self.log(f"《{info.title}》→ {len(chapters)} 话")
        self.log(f"输出：{root}")
        self.log(f"引擎：{rep.engine}")
        if o.dry_run:
            for ch in chapters:
                folder = root / core.safe_name(ch.folder_name)
                state = "已下载" if core._has_images(folder) else "待下载"
                self.log(f"  · {ch.label}（{state}）")
            self.log("预演模式：不下载、不翻译、不写文件。")
            rep.seconds = time.time() - t0
            return rep

        # 记录「这本书来自哪个源站、每个话号对应源站哪个章节地址」，书架据此
        # 展示真实来源并校验话号映射；即使后面某话失败也不影响其它已选话。
        self._write_manifest(info, chapters, root)

        if o.mode in ("overlay", "all") and not tr.have_pillow():
            raise tr.TranslateError("嵌字回图需要 Pillow：pip install pillow")
        # 服务端出图的模式不需要本地字体，别为了它去找字体
        fonts = None
        if o.mode in ("overlay", "all") and (o.local_render or "self") != "service":
            fonts = self.fonts()

        tr_obj = self.translator()
        topt = self.translate_options()
        dl = core.Downloader(
            scraper=self.scraper(), out_root=o.out_dir, jobs=max(1, int(o.dl_jobs)),
            make_cbz=False, overwrite=bool(o.overwrite),
            log=self.log, on_progress=lambda d, t: self.on_progress("下载", d, t))

        for i, ch in enumerate(chapters, 1):
            if self.stop_flag():
                rep.stopped = True
                self.log("已停止。")
                break
            c0 = time.time()
            out = ChapterOutcome(chapter=ch)
            rep.outcomes.append(out)
            folder = root / core.safe_name(ch.folder_name)

            self.log(f"—— ({i}/{len(chapters)}) {ch.label} ——")

            # 0) 断点跳过：成品 CBZ 已在，且不是强制重做 → 整话跳过（下载/翻译/打包都不重来）
            if not o.overwrite:
                done_cbz = done_dir / (core.safe_name(ch.folder_name) + ".cbz")
                if o.pack_cbz and done_cbz.is_file() and done_cbz.stat().st_size > 0:
                    out.cbz = done_cbz
                    out.from_cache = True
                    self.log(f"  ✓ 成品已存在，跳过（{done_cbz.name}）· 如需重做勾选“重新处理”")
                    continue

            # 1) 下载：没下过才下（断点续传交给下载器，它自己会跳过已有页）
            if o.overwrite or not core._has_images(folder):
                self.log("  下载中…")
                res = dl.download_chapter(info, ch)
                out.downloaded = res.ok
                if res.error:
                    out.error = f"下载失败：{res.error.splitlines()[0]}"
                    self.log(f"  × {out.error}")
                    out.seconds = time.time() - c0
                    continue
                if res.fail:
                    _w = f"下载缺 {res.fail} 页"
                    out.warning = (_w if not out.warning else out.warning + "；" + _w)
                    self.log(f"  △ 有 {res.fail} 页没下来（再跑一次会续传补齐）")
                if not core._has_images(folder):
                    out.error = "下载完成但目录里没有图片"
                    self.log(f"  × {out.error}")
                    out.seconds = time.time() - c0
                    continue
            else:
                self.log("  已下载过，跳过下载")

            # 即使本章命中旧下载无需重新下载，也补写/更新来源元数据，
            # 保证书架能把「话号 ↔ 源站章节」对上（兼容旧产物首次重跑）。
            core.write_json_file(folder / core.SOURCE_META_NAME, {
                "title": info.title,
                "manga_url": info.url,
                "manga_slug": info.slug,
                "number": ch.number,
                "label": ch.label,
                "slug": ch.slug,
                "url": ch.url,
                "source_base": self.source_base(),
                "updated_at": int(time.time()),
            })

            # 2) 翻译（识别 + 翻译 + 嵌字）
            try:
                page_rep = tr_obj.translate_folder(folder, topt, fonts=fonts)
            except tr.TranslateError as e:
                out.error = f"翻译失败：{e}"
                self.log(f"  × {out.error}")
                out.seconds = time.time() - c0
                continue
            if page_rep.error:
                out.error = f"翻译失败：{page_rep.error}"
                self.log(f"  × {out.error}")
                out.seconds = time.time() - c0
                continue

            out.pages = page_rep.ok_pages
            out.blocks = page_rep.blocks
            if page_rep.ok_pages == 0 and page_rep.failed:
                # 一页都没翻出来就别记成「成功 0 页」—— 那会让人以为这话本来就是空的
                first = page_rep.failed[0]
                out.error = (f"翻译失败：{len(page_rep.failed)} 页全部未完成"
                             f"（第 {first.index} 页：{first.error.splitlines()[0]}）")
                self.log(f"  × {out.error}")
                out.seconds = time.time() - c0
                continue
            if page_rep.failed:
                out.skipped_pages = len(page_rep.failed)
                _w = f"翻译失败 {out.skipped_pages} 页"
                out.warning = (_w if not out.warning else out.warning + "；" + _w)
                self.log(f"  △ {out.pages} 页完成，{out.skipped_pages} 页失败")
                for p in page_rep.failed[:3]:
                    self.log(f"      · 第 {p.index} 页：{p.error.splitlines()[0]}")
            else:
                self.log(f"  √ {out.pages} 页 / {out.blocks} 条译文")

            # 3) 单话成品（CBZ + 可下载的 TXT 译文）
            zh_dir = folder / tr.OUT_DIR_NAME
            if o.pack_cbz and zh_dir.is_dir():
                try:
                    out.cbz = _pack_dir(zh_dir, done_dir,
                                        core.safe_name(ch.folder_name) + ".cbz",
                                        info.title, ch, ch.label)
                    self.log(f"  → {out.cbz.relative_to(root)}")
                except Exception as e:  # noqa: BLE001
                    self.log(f"  ! 打包失败：{e}")
            txt_src = folder / tr.TEXT_NAME
            if o.pack_cbz and txt_src.is_file():
                try:
                    done_dir.mkdir(parents=True, exist_ok=True)
                    txt_dst = done_dir / (core.safe_name(ch.folder_name) + ".txt")
                    shutil.copyfile(txt_src, txt_dst)
                    self.log(f"  → {txt_dst.relative_to(root)}")
                except OSError as e:
                    self.log(f"  ! TXT 复制失败：{e}")

            out.seconds = time.time() - c0
            if not o.keep_images and zh_dir.is_dir():
                # 只留成品：原图和中文散图都清掉（CBZ 里已经有了）
                if out.cbz:
                    _purge_images(folder)
                else:
                    self.log("  ! 没打成 CBZ，原图先留着，免得连成品一起丢")

        # 4) 合集
        if o.merge and not rep.stopped:
            rep.merged_cbz = self._merge(rep, root, done_dir)

        rep.seconds = time.time() - t0
        rep.write()
        self.on_progress("完成", len(rep.outcomes), len(rep.outcomes))
        self.log(f"\n完成：{rep.summary()}（{rep.seconds:.0f}s）")
        return rep

    # -- 来源清单 ----------------------------------------------------------
    def _write_manifest(self, info: core.MangaInfo, chapters: Sequence[core.Chapter],
                        root: Path) -> None:
        """写/更新 `<漫画>/.manga.json`：源站 + 话号到源站章节地址的映射。"""
        path = root / core.MANGA_META_NAME
        data = core.read_json_file(path)
        data.update({
            "version": 1,
            "title": info.title,
            "url": info.url,
            "slug": info.slug,
            "cover": getattr(info, "cover", "") or "",
            "source_id": self.opt.source_id or "",
            "source_name": self.opt.source_name or "",
            "source_base": self.source_base(),
            "updated_at": int(time.time()),
        })
        cmap = data.get("chapters") if isinstance(data.get("chapters"), dict) else {}
        for ch in chapters:
            cmap[core.fmt_chapter_number(ch.number)] = {
                "number": ch.number,
                "label": ch.label,
                "slug": ch.slug,
                "url": ch.url,
                "folder": ch.folder_name,
            }
        data["chapters"] = cmap
        core.write_json_file(path, data)

    # -- 合集 ------------------------------------------------------------
    def _merge(self, rep: PipelineReport, root: Path,
               done_dir: Path) -> Optional[Path]:
        """把各话的中文散图按话号顺序合成一本合集 CBZ。

        文件名用 `001-003.jpg`（话序-页序）而不是保留 `Chapter 3/` 目录层级：
        一部分阅读器（尤其手机上的）只按文件名排序，目录层级会被拍平，
        拍平后不同话的同名 `001.jpg` 就会互相覆盖 —— 那是丢页，不是排序难看。
        """
        items: List[Tuple[int, Path]] = []
        for order, out in enumerate(rep.outcomes, 1):
            if not out.ok:
                continue
            zh = (rep.out_dir or root) / core.safe_name(out.chapter.folder_name) / tr.OUT_DIR_NAME
            if not zh.is_dir():
                continue
            pages = tr.list_page_images(zh, exclude_out=False)
            for p in pages:
                items.append((order, p))
        if len(items) < 2:
            self.log("  · 能进合集的中文页不足，跳过合集")
            return None

        name = core.safe_name(rep.manga) + " 合集.cbz"
        dst = done_dir / name
        done_dir.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_suffix(".part")
        per_chapter: Dict[int, int] = {}
        try:
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as z:
                for order, p in items:
                    per_chapter[order] = per_chapter.get(order, 0) + 1
                    arc = f"{order:03d}-{per_chapter[order]:03d}{p.suffix.lower()}"
                    z.write(p, arcname=arc)
                z.writestr("ComicInfo.xml", core._comic_info_xml(
                    rep.manga, "合集", "1", len(items)))
            if dst.exists():
                dst.unlink()
            tmp.replace(dst)
        except Exception as e:  # noqa: BLE001
            try:
                tmp.unlink()
            except OSError:
                pass
            self.log(f"  ! 合集打包失败：{e}")
            return None
        self.log(f"  → 合集 {dst.name}（{len(items)} 页 / {len(per_chapter)} 话）")
        return dst


# --------------------------------------------------------------------------
# 打包小工具
# --------------------------------------------------------------------------

def _pack_dir(src_dir: Path, dst_dir: Path, name: str, series: str,
              chapter: core.Chapter, title: str) -> Optional[Path]:
    files = tr.list_page_images(src_dir, exclude_out=False)
    if not files:
        return None
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / name
    tmp = dst.with_suffix(".part")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as z:
        for i, p in enumerate(files, 1):
            z.write(p, arcname=f"{i:03d}{p.suffix.lower()}")
        z.writestr("ComicInfo.xml", core._comic_info_xml(
            series, title, core.fmt_chapter_number(chapter.number), len(files)))
    if dst.exists():
        dst.unlink()
    tmp.replace(dst)
    return dst


def _purge_images(folder: Path) -> None:
    """清掉一话里的原图与中文散图，只留 CBZ。"""
    for p in folder.iterdir():
        if p.is_file() and p.suffix.lower() in IMG_EXTS:
            try:
                p.unlink()
            except OSError:
                pass
    zh = folder / tr.OUT_DIR_NAME
    if zh.is_dir():
        for p in zh.iterdir():
            if p.is_file() and p.suffix.lower() in IMG_EXTS:
                try:
                    p.unlink()
                except OSError:
                    pass


# --------------------------------------------------------------------------
# 环境体检
# --------------------------------------------------------------------------

def doctor(opt: Optional[PipelineOptions] = None) -> int:
    """把「跑不起来」的常见原因一次列清楚，省得用户一页一页试。"""
    opt = opt or PipelineOptions()
    rows: List[Tuple[str, Optional[bool], str]] = []

    rows.append(("Python", sys.version_info >= (3, 8), sys.version.split()[0]))

    try:
        import PIL
        rows.append(("Pillow（嵌字必需）", True, PIL.__version__))
    except ImportError:
        rows.append(("Pillow（嵌字必需）", False, "pip install pillow"))

    try:
        f = tr.find_cjk_font(opt.font or "")
        rows.append(("中文字体", True, f))
    except Exception as e:  # noqa: BLE001
        rows.append(("中文字体", False, str(e).splitlines()[0]))

    try:
        import tkinter  # noqa: F401
        rows.append(("图形界面（tkinter）", True, "可用"))
    except ImportError:
        rows.append(("图形界面（tkinter）", False, "装 python 时勾上 tcl/tk"))

    # GPU 单独一行：它不影响「能不能跑」，只影响「跑多快」，所以没卡时打 · 不算失败
    try:
        import manga_gpu
        g = manga_gpu.detect()
        rows.append(("GPU 加速", (True if g.active else None), manga_gpu.describe()))
        if g.present and not g.active and manga_gpu.hint():
            rows.append(("GPU 未启用", False, manga_gpu.hint().splitlines()[0]))
    except Exception as e:  # noqa: BLE001
        rows.append(("GPU 探测", None, f"{type(e).__name__}: {e}"))

    eng = (opt.engine or "localmt").lower()
    if eng == "local":
        try:
            import manga_ocr_bridge as b
            info = b.LocalEngine(b.LocalOptions(url=opt.local_url,
                                                 ocr_lang=opt.ocr_lang)).check()
            rows.append(("本地汉化服务", True, info))
        except Exception as e:  # noqa: BLE001
            rows.append(("本地汉化服务", False, str(e).splitlines()[0]))
    elif eng == "localmt":
        try:
            import manga18_local_translate as lt
            deps = lt.have_engine()
            rows.append(("离线翻译依赖(onnxruntime)", deps,
                         "可用" if deps else "缺 onnxruntime/numpy/tokenizers"))
            rows.append(("离线翻译模型(NLLB)", lt.models_ready(),
                         "就绪（首次翻译会自动下载）" if lt.models_ready() else "未下载，首次翻译自动下载"))
        except Exception as e:  # noqa: BLE001
            rows.append(("离线翻译引擎", False, str(e).splitlines()[0]))
    elif eng == "llm":
        try:
            import manga_llm
            cfg = manga_llm.load_config(
                {"provider": opt.llm_provider, "base": opt.llm_base,
                 "key": opt.llm_key, "model": opt.llm_model,
                 "glossary": opt.llm_glossary}, provider=opt.llm_provider)
            ok = bool(cfg.base and cfg.model)
            rows.append(("大模型接口", ok, f"{cfg.model or '(缺模型)'} @ {cfg.base or '(缺地址)'}"))
            rows.append(("大模型 Key", True if (cfg.key or cfg.is_local) else False,
                         "已配置" if cfg.key else ("本机模型，无需 Key" if cfg.is_local
                                                 else "未配置（MANGA_LLM_KEY 或界面里填）")))
            g = len(manga_llm.parse_glossary(cfg.glossary))
            if g:
                rows.append(("术语表", True, f"{g} 条"))
        except Exception as e:  # noqa: BLE001
            rows.append(("大模型引擎", False, str(e).splitlines()[0]))
    else:
        rows.append(("引擎", True, eng))

    # 没选 llm 也报一行：不然光看体检结果，根本不知道还有「大模型翻译」这条路。
    # 打 · 不算失败——没配 key 照样能用规则引擎。
    if eng != "llm":
        try:
            import manga_llm
            cfg = manga_llm.load_config({}, provider="")
            ready = bool(cfg.base and cfg.model and (cfg.key or cfg.is_local))
            rows.append(("大模型翻译（可选）", None,
                         f"可用：{cfg.model} @ {cfg.provider}" if ready
                         else "未配置；要用加 --engine llm 并填 MANGA_LLM_KEY"))
        except Exception:  # noqa: BLE001
            pass

    # 最高准确率档（--llm-hq）依赖服务端的漫画 VLM，单独报一行让人知道装没装。
    try:
        import manga_ocr_bridge as b
        h = b.LocalClient(b.LocalOptions(url=opt.local_url)).health()
        if h.get("hq_available"):
            rows.append(("最高准确率(VLM识别)", True, "就绪；--engine llm --llm-hq 可用"))
        else:
            rows.append(("最高准确率(VLM识别)", None,
                         "未装；要最高准确率先跑 download_models.py --with-vlm"))
    except Exception:  # noqa: BLE001
        pass  # 服务没起就别刷屏，local 引擎那行已经报了

    # 中文占两格：按字符数 ljust 会把「GPU 加速」和「本地汉化服务」排歪
    def _w(s: str) -> int:
        return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)

    width = max(_w(n) for n, _, _ in rows)
    bad = 0
    for name, ok, note in rows:
        mark = "√" if ok else ("×" if ok is False else "·")
        if ok is False:
            bad += 1
        print(f"  {mark} {name}{' ' * (width - _w(name))}  {note}")
    print()
    if bad:
        print(f"{bad} 项没准备好，按上面的提示补一下。")
    else:
        print("环境齐了，可以跑 `python manga_pipeline.py run <漫画地址> --chapters 1-5`。")
    return 0 if not bad else 1


# --------------------------------------------------------------------------
# 命令行
# --------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="manga_pipeline.py",
        description="manga18.club 一键汉化：选漫画 → 选话 → 出成品",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""例子:
  # 先看看站上有什么
  python manga_pipeline.py search "secret class"
  python manga_pipeline.py chapters https://manga18.club/manhwa/secret-class

  # 只汉化第 3 到第 8 话，出单话 CBZ + 合集
  python manga_pipeline.py run https://manga18.club/manhwa/secret-class \\
      --chapters 3-8 --out ./漫画

  # 服务在另一台机器、并且要极致精度
  python manga_pipeline.py run secret-class --chapters 1-3 \\
      --local-url http://192.168.1.9:8000 --local-hq

  # 环境体检
  python manga_pipeline.py doctor
""")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp: argparse.ArgumentParser, need_target: bool = False) -> None:
        if need_target:
            sp.add_argument("target", help="漫画主页地址，或 slug（如 secret-class）")
        sp.add_argument("--proxy", default="", help="HTTP/HTTPS 代理，例如 http://127.0.0.1:7890")
        sp.add_argument("--cookie", default="", help="自定义 Cookie（站点要人机校验时用）")
        sp.add_argument("--timeout", type=float, default=30.0, help="单次请求超时（默认 30）")
        sp.add_argument("-q", "--quiet", action="store_true", help="安静模式")

    sp_s = sub.add_parser("search", help="按关键词找漫画")
    sp_s.add_argument("keyword")
    sp_s.add_argument("--limit", type=int, default=30)
    common(sp_s)

    sp_b = sub.add_parser("browse", help="翻站上的漫画列表（不输关键词）")
    sp_b.add_argument("--page", type=int, default=1)
    common(sp_b)

    sp_c = sub.add_parser("chapters", help="看某本漫画有哪些话")
    common(sp_c, need_target=True)

    sp_r = sub.add_parser("run", help="下载 + 汉化 + 出成品")
    common(sp_r, need_target=True)
    sp_r.add_argument("--chapters", default="", help='要汉化的话，例如 "3-8,12,15-"（默认全部）')
    sp_r.add_argument("--out", default="", help="输出目录（默认 ./downloads）")
    sp_r.add_argument("--engine", default="localmt",
                      choices=("localmt", "local", "vision", "llm", "ocr", "paddle", "ppocr",
                               "umi", "v3"),
                      help="localmt=本地识别+本地翻译(完整离线，默认)；"
                           "llm=本地识别+大模型翻译；"
                           "v3=v3.2 整页流水线（RT-DETR + 双 OCR + SAM/LaMa 字形擦除）")
    sp_r.add_argument("--mode", default="overlay", choices=("overlay", "text", "json", "all"))
    sp_r.add_argument("--pages", default="", help='只翻某几页，例如 "1-5,8"')
    sp_r.add_argument("--dl-jobs", type=int, default=5, help="下载并发（默认 5）")
    sp_r.add_argument("--tr-jobs", type=int, default=3, help="翻译并发（默认 3）")
    sp_r.add_argument("--no-cbz", action="store_true", help="不打包单话 CBZ")
    sp_r.add_argument("--no-merge", action="store_true", help="不合成合集")
    sp_r.add_argument("--no-images", action="store_true", help="打完包后删掉散图，只留 CBZ")
    sp_r.add_argument("--overwrite", action="store_true", help="重下重翻（忽略缓存）")
    sp_r.add_argument("--no-sfx", action="store_true", help="不翻拟声词")
    sp_r.add_argument("--font", default="", help="嵌字用的中文字体文件")
    sp_r.add_argument("--dry-run", action="store_true", help="只列计划，不下载不翻译")
    g = sp_r.add_argument_group("本地汉化服务（--engine local）")
    g.add_argument("--local-url", default="http://127.0.0.1:8000")
    g.add_argument("--local-hq", action="store_true", help="极致精度（VLM 逐气泡，慢）")
    g.add_argument("--ocr-lang", default="auto", choices=("auto", "ko", "ja", "zh", "en"),
                   help="强制识别语种；韩漫水印常让自动检测判成英文，建议写 ko")
    g.add_argument("--local-render", default="self", choices=("self", "service"),
                   help="self=用本项目嵌字；service=直接用服务端回填好的图")
    g.add_argument("--local-auth", default="", help="服务在 Basic Auth 反代后面时填 user:pass")
    v = sp_r.add_argument_group("视觉模型（--engine vision）")
    v.add_argument("--provider", default="")
    v.add_argument("--api-base", default="")
    v.add_argument("--api-key", default="")
    v.add_argument("--model", default="")
    m = sp_r.add_argument_group("大模型翻译（--engine llm）")
    m.add_argument("--llm-provider", default="",
                   help="deepseek / qwen / zhipu / moonshot / siliconflow / ollama / vllm …")
    m.add_argument("--llm-base", default="", help="OpenAI 兼容接口地址（覆盖服务商预设）")
    m.add_argument("--llm-key", default="", help="API Key（本机模型不用填）")
    m.add_argument("--llm-model", default="", help="模型名，例如 deepseek-chat")
    m.add_argument("--llm-glossary", default="", help="术语表：每行 原名=译名")
    m.add_argument("--llm-batch", type=int, default=24, help="每次请求几条气泡（默认 24）")
    m.add_argument("--llm-context", type=int, default=8, help="带多少条前文译文做参考")
    m.add_argument("--llm-temperature", type=float, default=0.3)
    m.add_argument("--llm-hq", action="store_true",
                   help="最高准确率：服务端漫画 VLM 逐气泡识别原文 + 大模型翻译（需 manga-ocr HQ 可用）")
    w = sp_r.add_argument_group("v3.2 流水线（--engine v3）")
    w.add_argument("--v3-model-dir", default="",
                   help="v3 模型目录（默认 MANGA_V3_MODEL_DIR 或 src/models/v3）")
    w.add_argument("--v3-render", default="v3", choices=("v3", "self"),
                   help="v3=流水线字形级擦除+排版（默认）；self=用本项目渲染器")
    w.add_argument("--v3-translate", default="auto",
                   choices=("auto", "llm", "localmt", "free", "tri"),
                   help="v3 的翻译后端：auto 有 LLM 用 LLM 否则本机 NLLB；tri=本机 Tri-1.8B")
    w.add_argument("--no-v3-sam", action="store_true",
                   help="关闭 SAM 字形级分割（text_free 改用笔画/墨迹 mask）")
    w.add_argument("--no-v3-lama", action="store_true",
                   help="关闭 LaMa 背景修复（改用 OpenCV TELEA）")
    w.add_argument("--no-v3-ft", action="store_true",
                   help="关闭 Manga-ft 拟声词/艺术字识别（改用 Qota）")

    sub.add_parser("doctor", help="检查环境（Pillow / 字体 / 本地服务）")
    return p


def _opt_from_args(a) -> PipelineOptions:
    o = PipelineOptions()
    o.proxy = getattr(a, "proxy", "") or ""
    o.cookie = getattr(a, "cookie", "") or ""
    o.timeout = float(getattr(a, "timeout", 30.0) or 30.0)
    o.engine = getattr(a, "engine", "local") or "local"
    if getattr(a, "out", ""):
        o.out_dir = Path(a.out)
    o.chapters = getattr(a, "chapters", "") or ""
    o.mode = getattr(a, "mode", "overlay") or "overlay"
    o.pages = getattr(a, "pages", "") or ""
    o.dl_jobs = int(getattr(a, "dl_jobs", 5) or 5)
    o.tr_jobs = int(getattr(a, "tr_jobs", 3) or 3)
    o.pack_cbz = not getattr(a, "no_cbz", False)
    o.merge = not getattr(a, "no_merge", False)
    o.keep_images = not getattr(a, "no_images", False)
    o.overwrite = bool(getattr(a, "overwrite", False))
    o.no_sfx = bool(getattr(a, "no_sfx", False))
    o.font = getattr(a, "font", "") or ""
    o.dry_run = bool(getattr(a, "dry_run", False))
    o.local_url = getattr(a, "local_url", o.local_url) or o.local_url
    o.local_hq = bool(getattr(a, "local_hq", False))
    o.local_render = getattr(a, "local_render", "self") or "self"
    o.ocr_lang = getattr(a, "ocr_lang", "auto") or "auto"
    o.provider = getattr(a, "provider", "") or ""
    o.api_base = getattr(a, "api_base", "") or ""
    o.api_key = getattr(a, "api_key", "") or ""
    o.model = getattr(a, "model", "") or ""
    o.api_proxy = o.proxy
    o.llm_provider = getattr(a, "llm_provider", "") or ""
    o.llm_base = getattr(a, "llm_base", "") or ""
    o.llm_key = getattr(a, "llm_key", "") or ""
    o.llm_model = getattr(a, "llm_model", "") or ""
    o.llm_glossary = getattr(a, "llm_glossary", "") or ""
    o.llm_batch = int(getattr(a, "llm_batch", 24) or 24)
    o.llm_context = int(getattr(a, "llm_context", 8) or 8)
    o.llm_temperature = float(getattr(a, "llm_temperature", 0.3) or 0.3)
    o.llm_hq = bool(getattr(a, "llm_hq", False))
    o.v3_model_dir = getattr(a, "v3_model_dir", "") or ""
    o.v3_render = getattr(a, "v3_render", "v3") or "v3"
    o.v3_sam = not getattr(a, "no_v3_sam", False)
    o.v3_lama = not getattr(a, "no_v3_lama", False)
    o.v3_ft = not getattr(a, "no_v3_ft", False)
    o.v3_translate = getattr(a, "v3_translate", "auto") or "auto"
    return o


def _print_items(items: Sequence[dict]) -> None:
    if not items:
        print("（没有结果）")
        return
    for i, it in enumerate(items, 1):
        title = str(it.get("title") or "(无标题)")
        url = str(it.get("url") or "")
        print(f"{i:>3}. {title}")
        if url:
            print(f"     {url}")


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    opt = _opt_from_args(args)
    quiet = bool(getattr(args, "quiet", False))

    if args.cmd == "doctor":
        print("环境体检：")
        return doctor(opt)

    log = (lambda m: None) if quiet else (lambda m: print(m, flush=True))
    pipe = Pipeline(opt, log=log)

    try:
        if args.cmd == "search":
            _print_items(pipe.search(args.keyword, limit=getattr(args, "limit", 30)))
            return 0
        if args.cmd == "browse":
            _print_items(pipe.browse(page=getattr(args, "page", 1)))
            return 0
        if args.cmd == "chapters":
            info = pipe.chapters(args.target)
            print(f"\n《{info.title}》  {info.url}")
            print(f"共 {len(info.chapters)} 话（旧 → 新）：")
            for c in info.chapters:
                print(f"  {core.fmt_chapter_number(c.number):>6}  {c.label}")
            print("\n挑几话汉化："
                  f"\n  python manga_pipeline.py run {args.target} --chapters 1-5")
            return 0
        if args.cmd == "run":
            info = pipe.chapters(args.target)
            picked = pipe.pick(info, opt.chapters)
            if not picked:
                print("没选中任何话。用 --chapters 指定，例如 --chapters 1-5")
                return 2
            rep = pipe.run(info, picked)
            rep.write()
            print()
            print(f"成品目录：{(rep.out_dir or Path('.')) / DONE_DIR}")
            if rep.failed_chapters:
                print(f"有 {len(rep.failed_chapters)} 话没成功，再跑一次同样的命令会只补没完成的。")
                return 1
            return 0
    except KeyboardInterrupt:
        print("\n已中断。")
        return 130
    except (core.SiteError, tr.TranslateError, ValueError) as e:
        print(f"\n× {e}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
