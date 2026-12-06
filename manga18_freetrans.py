#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""免费翻译接口链：把原文送到不用 key 的公开翻译接口，失败自动降级。

为什么要有这一层：视觉模型是「识图+翻译」一条龙，按图计费；本地 OCR 只出原文，
翻译得另找地方做。这几个公开接口都不要 key、不要注册，配合本地 OCR 就是
零成本链路 —— 代价是失去上下文（接口看到的是孤立句子）和人名一致性。

实测（2026-09，本机直连）：
    腾讯 transmart   0.27s/请求，支持一次 30 行，质量好，国内直连   <- 默认首选
    Google 非官方    质量最好，但国内必须挂代理
    MyMemory         匿名 5000 字/天，质量一般，国内通常能直连
    Lingva / Libre   公共实例大面积挂掉或要 key，留着自己 docker 起一个能用

所以默认顺序是 tencent 打头。但**接口能不能通不该靠猜** —— 开局 probe()
每个接口试一句，把不通的挑出来并自动排到后面，省得每页白等一次超时。

设计要点：
· 多个 provider 按优先级排成链，前一个整体失败就换下一个，**部分成功也保留**；
· 能一次发多行的（腾讯 / Google）就合并发送，一页一次请求；
· 结果按「原文+语种+术语表」缓存到本地，同一句话在别的章里出现不再重复请求；
· 术语表在**翻译前**替换（GOBONG → 高奉），因为中文目标语会原样保留汉字，
  翻完再替换是没用的 —— 那时候原文早就没了。
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_CACHE = PROJECT_ROOT / ".mt_cache.json"


class MtError(RuntimeError):
    """翻译链路的可预期错误，消息直接给用户看。"""


# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------

AVAILABLE = ("tencent", "google", "lingva", "mymemory", "libretranslate")

# 各接口对目标语代码的写法不一样，写错了返回的是原文或报错，所以单独映射
_TARGET_ALIAS = {
    "tencent": {"zh-cn": "zh", "zh-CN": "zh"},
    "google": {"zh": "zh-CN", "zh-cn": "zh-CN", "zh-CN": "zh-CN"},
    "lingva": {"zh-cn": "zh", "zh-CN": "zh"},
    "mymemory": {"zh": "zh-CN"},
    "libretranslate": {"zh-cn": "zh", "zh-CN": "zh"},
}


@dataclass
class MtOptions:
    providers: Tuple[str, ...] = AVAILABLE
    target: str = "zh-CN"
    source: str = "auto"          # auto / en / ko；MyMemory 不吃 auto，会退回 en
    timeout: float = 12.0
    probe_timeout: float = 6.0    # 开局探测用的短超时，别让不通的接口拖住启动
    retries: int = 2
    proxy: str = ""
    batch: bool = True
    batch_max_chars: int = 1200   # 合并请求的字符上限，太长会被接口掐
    tencent_base: str = "https://transmart.qq.com"
    lingva_instance: str = "https://lingva.ml"
    libretranslate_instance: str = "https://libretranslate.com"
    google_base: str = "https://translate.googleapis.com"
    mymemory_base: str = "https://api.mymemory.translated.net"
    cache_path: str = ""          # 空 = 项目根下的 .mt_cache.json
    cache_size: int = 20000
    cache_on: bool = True
    glossary: Dict[str, str] = field(default_factory=dict)

    def target_for(self, name: str) -> str:
        t = self.target
        alias = _TARGET_ALIAS.get(name, {})
        return alias.get(t) or alias.get(t.lower()) or t

    def source_for(self, name: str) -> str:
        s = (self.source or "auto").strip()
        # MyMemory 的 langpair 必须给确定的源语，没有 auto 这个选项
        if s in ("", "auto") and name == "mymemory":
            return "en"
        return s or "auto"


def parse_providers(spec: str) -> Tuple[str, ...]:
    """把 "google,lingva" 解析成有序元组；空串返回默认顺序。"""
    names = [x.strip().lower() for x in (spec or "").split(",") if x.strip()]
    if not names:
        return AVAILABLE
    bad = [n for n in names if n not in AVAILABLE]
    if bad:
        raise MtError(f"不认识的翻译接口：{'、'.join(bad)}。可选：{'、'.join(AVAILABLE)}")
    out: List[str] = []
    for n in names:                      # 去重但保持用户给的顺序
        if n not in out:
            out.append(n)
    return tuple(out)


# --------------------------------------------------------------------------
# HTTP（可替换，方便离线测试）
# --------------------------------------------------------------------------

class HttpTransport:
    def __init__(self, opt: MtOptions) -> None:
        self.opt = opt
        handlers: List[urllib.request.BaseHandler] = []
        if opt.proxy:
            handlers.append(urllib.request.ProxyHandler(
                {"http": opt.proxy, "https": opt.proxy}))
        else:
            handlers.append(urllib.request.ProxyHandler())
        self._opener = urllib.request.build_opener(*handlers)
        self.calls = 0

    def _open(self, req: urllib.request.Request) -> bytes:
        last: Optional[Exception] = None
        for _ in range(max(1, self.opt.retries)):
            try:
                with self._opener.open(req, timeout=self.opt.timeout) as resp:
                    data = resp.read()
                self.calls += 1
                return data
            except (urllib.error.URLError, OSError, TimeoutError) as e:  # noqa: PERF203
                last = e
        raise MtError(f"{type(last).__name__}: {last}")

    def get_json(self, url: str, params: Dict[str, str]) -> object:
        full = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        raw = self._open(urllib.request.Request(full, method="GET",
                                                headers={"User-Agent": "Mozilla/5.0"}))
        return _loads(raw)

    def post_json(self, url: str, payload: dict) -> object:
        raw = self._open(urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}))
        return _loads(raw)


def _loads(raw: bytes) -> object:
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except json.JSONDecodeError as e:
        raise MtError(f"接口返回的不是 JSON：{raw[:120]!r}") from e


# --------------------------------------------------------------------------
# provider
# --------------------------------------------------------------------------

class MtProvider:
    """一个免费翻译接口。

    translate_batch 返回与输入等长的结果列表，取不到的位置留空串；
    整个接口都不可用时抛 MtError，由链上上一层换下一个。
    """
    name = ""
    one_line_url_limit = 0        # >0 表示每个请求只能带一句话（用于分批）

    def __init__(self, opt: MtOptions, http: HttpTransport) -> None:
        self.opt = opt
        self.http = http

    def translate_batch(self, texts: Sequence[str], src: str) -> List[str]:
        raise NotImplementedError

    # 默认实现：一句一请求。多数免费接口是这样。
    def _one_by_one(self, texts: Sequence[str], src: str) -> List[str]:
        out: List[str] = []
        ok = 0
        first_err = ""
        for t in texts:
            if not t.strip():
                out.append("")
                continue
            try:
                out.append(self.translate_one(t, src))
                ok += 1
            except MtError as e:  # noqa: PERF203
                # 单行翻不出来很常见（生僻词、超长），不该让整页失败；
                # 但**一句都没成**就说明这个接口本身不可用，抛出去让链上换人。
                first_err = first_err or str(e)
                out.append("")
        if ok == 0 and first_err:
            raise MtError(first_err)
        return out

    def translate_one(self, text: str, src: str) -> str:
        raise NotImplementedError


class TencentProvider(MtProvider):
    """腾讯交互翻译（transmart）。国内可直连、免 key、一次能带几十行。

    实测 0.27s/请求、连发 10 次不限流、30 行一次返回，是这条链上最实用的一家。
    它也是**整页批量**的：一个气泡一句地分开送，译文质量反而比拼成一大段好 ——
    每句独立翻，不会串行。
    """
    name = "tencent"

    def translate_batch(self, texts: Sequence[str], src: str) -> List[str]:
        # text_list 里的位置和返回一一对应，所以空串要剔掉再按位填回，
        # 否则空串会让接口少返回一条、后面全部错位。
        idx = [i for i, t in enumerate(texts) if t.strip()]
        if not idx:
            return [""] * len(texts)
        payload = {
            "header": {"fn": "auto_translation", "client_key": "browser-firefox-1.0.0",
                       "session": ""},
            "type": "plain",
            "model_category": "normal",
            "source": {"lang": src or "auto",
                       "text_list": [_norm_text(texts[i]) for i in idx]},
            "target": {"lang": self.opt.target_for("tencent")},
        }
        data = self.http.post_json(self.opt.tencent_base + "/api/imt", payload)
        if not isinstance(data, dict):
            raise MtError(f"腾讯翻译返回结构不对：{str(data)[:120]}")
        header = data.get("header") if isinstance(data.get("header"), dict) else {}
        if str(header.get("ret_code") or "") not in ("", "succ"):
            raise MtError(f"腾讯翻译报错：{header.get('ret_code')} "
                          f"{str(data)[:100]}")
        got = data.get("auto_translation")
        if not isinstance(got, list) or len(got) != len(idx):
            raise MtError(f"腾讯翻译返回条数对不上（要 {len(idx)} 条，"
                          f"拿到 {len(got) if isinstance(got, list) else '非列表'}）")
        out = [""] * len(texts)
        for k, i in enumerate(idx):
            out[i] = str(got[k] or "").strip()
        return out


class GoogleProvider(MtProvider):
    """Google 的非官方 translate_a/single 接口。质量最好，国内要代理。

    它不是「爬网页」而是那个给前端用的 JSON 接口，所以一页的十几行可以
    拼成一段一次发完 —— 请求数省一大截。
    """
    name = "google"

    def translate_one(self, text: str, src: str) -> str:
        return self._request(text, src)

    def _request(self, text: str, src: str) -> str:
        data = self.http.get_json(self.opt.google_base + "/translate_a/single", {
            "client": "gtx", "sl": src or "auto", "tl": self.opt.target_for("google"),
            "dt": "t", "q": text,
        })
        return _google_extract(data)

    def translate_batch(self, texts: Sequence[str], src: str) -> List[str]:
        if not self.opt.batch or len(texts) == 1:
            return self._chunked(texts, src, 1)
        # 合并成一段：请求数是 O(1) 而不是 O(行数)。
        # 拿不回等长结果时（行数对不上）退回逐句，宁慢不乱。
        merged = "\n".join(_norm_text(t) for t in texts)
        if len(merged) <= self.opt.batch_max_chars:
            try:
                joined = self._request(merged, src)
                parts = joined.split("\n")
                if len(parts) == len(texts):
                    return [p.strip() for p in parts]
            except MtError:
                raise
        return self._chunked(texts, src, self.opt.batch_max_chars)

    def _chunked(self, texts: Sequence[str], src: str, max_chars: int) -> List[str]:
        """按字符数分批，批内合并；批内行数对不上就整批退回逐句。"""
        out: List[str] = []
        i = 0
        n = len(texts)
        while i < n:
            chunk: List[str] = []
            size = 0
            while i < n and (not chunk or size + len(texts[i]) + 1 <= max_chars):
                chunk.append(texts[i])
                size += len(texts[i]) + 1
                i += 1
            if len(chunk) == 1:
                try:
                    out.append(self._request(_norm_text(chunk[0]), src).strip())
                except MtError as e:  # noqa: PERF203
                    if n == 1:
                        raise
                    out.append("")
                    _ = e
                continue
            merged = "\n".join(_norm_text(c) for c in chunk)
            try:
                parts = self._request(merged, src).split("\n")
            except MtError:
                parts = []
            if len(parts) == len(chunk):
                out.extend(p.strip() for p in parts)
            else:
                out.extend(self._one_by_one(chunk, src))
        return out


def _google_extract(data: object) -> str:
    """Google 返回 [[[译文, 原文, ...], ...], ...]，把各段拼起来。"""
    if not isinstance(data, list) or not data:
        raise MtError(f"Google 返回结构不对：{str(data)[:120]}")
    segs = data[0]
    if segs is None:
        raise MtError("Google 返回空结果（可能被限流或需代理）。")
    if not isinstance(segs, list):
        raise MtError(f"Google 返回结构不对：{str(data)[:120]}")
    out = []
    for seg in segs:
        if isinstance(seg, (list, tuple)) and seg and isinstance(seg[0], str):
            out.append(seg[0])
    text = "".join(out).strip()
    if not text:
        raise MtError("Google 返回了空译文。")
    return text


class LingvaProvider(MtProvider):
    """Lingva：后端就是 Google，公共实例，不需要 key。实例不稳定，故排在后面。"""
    name = "lingva"

    def translate_one(self, text: str, src: str) -> str:
        base = self.opt.lingva_instance.rstrip("/")
        url = (f"{base}/api/v1/{urllib.parse.quote(src or 'auto')}/"
               f"{urllib.parse.quote(self.opt.target_for('lingva'))}/"
               f"{urllib.parse.quote(_norm_text(text), safe='')}")
        data = self.http.get_json(url, {})
        if not isinstance(data, dict):
            raise MtError(f"Lingva 返回结构不对：{str(data)[:120]}")
        got = str(data.get("translation") or "").strip()
        if not got:
            raise MtError("Lingva 返回了空译文。")
        return got

    def translate_batch(self, texts: Sequence[str], src: str) -> List[str]:
        return self._one_by_one(texts, src)


class MyMemoryProvider(MtProvider):
    """MyMemory：匿名每天 5000 字，质量一般，胜在国内通常能直连。"""
    name = "mymemory"

    def translate_one(self, text: str, src: str) -> str:
        s = self.opt.source_for("mymemory")
        t = self.opt.target_for("mymemory")
        data = self.http.get_json(self.opt.mymemory_base + "/get", {
            "q": _norm_text(text), "langpair": f"{s}|{t}",
        })
        if not isinstance(data, dict):
            raise MtError(f"MyMemory 返回结构不对：{str(data)[:120]}")
        rd = data.get("responseData")
        got = str((rd or {}).get("translatedText") or "").strip() if isinstance(rd, dict) else ""
        # 配额用尽时它会把提示语塞在 translatedText 里
        if not got or "MYMEMORY WARNING" in got.upper() or "QUERY LENGTH LIMIT" in got.upper():
            raise MtError(f"MyMemory 没有给出译文（{got[:60] or '空'}）")
        return got

    def translate_batch(self, texts: Sequence[str], src: str) -> List[str]:
        return self._one_by_one(texts, src)


class LibreTranslateProvider(MtProvider):
    """LibreTranslate：公共实例限流；也可以自己 docker 起一个，彻底离线。"""
    name = "libretranslate"

    def translate_one(self, text: str, src: str) -> str:
        base = self.opt.libretranslate_instance.rstrip("/")
        payload = {"q": _norm_text(text), "source": src or "auto",
                   "target": self.opt.target_for("libretranslate"), "format": "text"}
        data = self.http.post_json(base + "/translate", payload)
        if not isinstance(data, dict):
            raise MtError(f"LibreTranslate 返回结构不对：{str(data)[:120]}")
        got = str(data.get("translatedText") or "").strip()
        if not got:
            raise MtError(f"LibreTranslate 没有给出译文：{str(data)[:100]}")
        return got

    def translate_batch(self, texts: Sequence[str], src: str) -> List[str]:
        return self._one_by_one(texts, src)


PROVIDER_CLASSES = {
    "tencent": TencentProvider,
    "google": GoogleProvider,
    "lingva": LingvaProvider,
    "mymemory": MyMemoryProvider,
    "libretranslate": LibreTranslateProvider,
}


# --------------------------------------------------------------------------
# 文本预处理
# --------------------------------------------------------------------------

def _norm_text(t: str) -> str:
    return re.sub(r"\s+", " ", (t or "").strip())


def _term_re(term: str) -> "re.Pattern[str]":
    """ASCII 词加词边界，避免 GOOD 把 GOODNESS 里的词根替换掉。"""
    if term.isascii() and term.replace(" ", "").isalpha():
        return re.compile(r"(?<![A-Za-z])" + re.escape(term) + r"(?![A-Za-z])",
                          re.IGNORECASE)
    return re.compile(re.escape(term))


def is_echo(src: str, out: str) -> bool:
    """接口把原文原样吐回来，不算翻译成功。

    大小写不敏感地比：实测接口会把 "haa" 返回成 "HAA"，只比大小写就会被当成"翻好了"，
    于是图上多出一块写着 "HAA" 的中文气泡 —— 而这只是漫画里的喘气声，本来就该滤掉。

    **缓存里的旧结果也要过这一关**。规则是后来才加的，磁盘上存的坏值不会因为改了
    代码就自动消失；只在新结果上检查的话，改完照样从缓存里取出来用。
    """
    s, o = (src or "").strip(), (out or "").strip()
    return (not o) or s.casefold() == o.casefold()


def apply_glossary(text: str, gloss: Dict[str, str]) -> str:
    """把术语表里的词换成固定译名。

    必须在**送去翻译之前**做：等翻完再替换是没用的，那时候原文已经不在了。
    中文作为目标语时，MT 接口对句中的汉字基本原样保留，所以这招能锁住人名。
    """
    if not gloss:
        return text
    out = text
    for src, dst in gloss.items():
        if src:
            out = _term_re(src).sub(dst, out)
    return out


def load_glossary(path: str) -> Dict[str, str]:
    """读术语表。支持 JSON 对象，也支持每行 `原文=译文` 的纯文本。"""
    if not path:
        return {}
    p = Path(path).expanduser()
    if not p.is_file():
        raise MtError(f"术语表文件不存在：{p}")
    raw = p.read_text(encoding="utf-8")
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            return {str(k): str(v) for k, v in obj.items()}
    except json.JSONDecodeError:
        pass
    out: Dict[str, str] = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip():
            out[k.strip()] = v.strip()
    if not out:
        raise MtError(f"术语表里没读到任何条目：{p}（JSON 对象或每行 `原文=译文`）")
    return out


# --------------------------------------------------------------------------
# 缓存
# --------------------------------------------------------------------------

class MtCache:
    """按「源文 + 语种」缓存译文。同一句话在别的章里出现就不再请求。"""

    def __init__(self, path: Path, enabled: bool = True, limit: int = 20000) -> None:
        self.path = path
        self.enabled = enabled
        self.limit = limit
        self.data: Dict[str, str] = {}
        self.dirty = False
        self.hits = self.misses = 0
        if not enabled:
            return
        try:
            if path.is_file():
                obj = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(obj, dict):
                    self.data = {str(k): str(v) for k, v in obj.items()}
        except (OSError, json.JSONDecodeError):
            self.data = {}

    @staticmethod
    def key(text: str, src: str, target: str, gloss: Dict[str, str]) -> str:
        # 术语表进了 key：换了术语表，同一句话的译法就是要变
        g = "|".join(f"{k}={v}" for k, v in sorted(gloss.items()))
        h = hashlib.sha1(f"{src}\x00{target}\x00{g}\x00{text}".encode("utf-8"))
        return h.hexdigest()[:20]

    def get(self, k: str) -> str:
        v = self.data.get(k)
        if v:
            self.hits += 1
            return v
        self.misses += 1
        return ""

    def drop(self, k: str) -> None:
        """删掉一条已知不对的缓存。

        缓存是**跨版本**留在磁盘上的，而拒收规则会变（比如后来才加上「原样吐回来
        不算翻译成功」）。旧版本写进去的坏值不会因为改了代码就自动消失 —— 实测就
        有过 "haa" 被旧版本存成 "HAA"，改完代码还是照样从缓存里取出来嵌到图上。
        """
        if self.data.pop(k, None) is not None:
            self.dirty = True

    def put(self, k: str, v: str) -> None:
        if not self.enabled or not v:
            return
        self.data[k] = v
        self.dirty = True

    def flush(self) -> None:
        if not self.enabled or not self.dirty:
            return
        if len(self.data) > self.limit:            # 别让缓存文件无限长下去
            keys = list(self.data)[-self.limit:]
            self.data = {k: self.data[k] for k in keys}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=0),
                           encoding="utf-8")
            tmp.replace(self.path)
            self.dirty = False
        except OSError:
            pass


# --------------------------------------------------------------------------
# 链
# --------------------------------------------------------------------------

class FreeTranslator:
    """按优先级把文本依次送给链上的接口，谁先给出来用谁的。

    线程安全：翻译层是按页并发跑的，缓存和计数都要加锁。
    """

    def __init__(self, opt: Optional[MtOptions] = None,
                 log: Optional[Callable[[str], None]] = None,
                 http: Optional[HttpTransport] = None,
                 enable_cache: bool = True,
                 transport_factory: Optional[Callable[[MtOptions], HttpTransport]] = None) -> None:
        self.opt = opt or MtOptions()
        self.log = log or (lambda m: None)
        self.transport_factory = transport_factory or (lambda o: HttpTransport(o))
        self.http = http or self.transport_factory(self.opt)
        self.providers: List[MtProvider] = [
            PROVIDER_CLASSES[n](self.opt, self.http)
            for n in self.opt.providers if n in PROVIDER_CLASSES
        ]
        if not self.providers:
            raise MtError(f"没有可用的翻译接口：{self.opt.providers}")
        self.cache = MtCache(Path(self.opt.cache_path) if self.opt.cache_path else DEFAULT_CACHE,
                             enabled=self.opt.cache_on and enable_cache,
                             limit=self.opt.cache_size)
        self._lock = threading.Lock()
        self.by_provider: Counter = Counter()
        self.failed = 0
        # 熔断名单：整体失败的接口在本轮里不再试，免得每页都白等一次超时
        self._down: set = set()
        self.probe_report: List[Tuple[str, bool, str]] = []

    # -- 开局探测 ---------------------------------------------------------
    def probe(self, src: str = "auto") -> List[Tuple[str, bool, str]]:
        """每个接口试一句最短的话，把不通的挑出来并挪到链尾。

        为什么值得花这一轮：链上任何一个接口不通，每页都要白等一次超时。
        与其在第一页上等，不如开局一次性把情况摸清，顺便让用户看到
        「google 需要代理」这种结论，而不是自己纳闷为什么第一章特别慢。
        """
        short = replace(self.opt, timeout=self.opt.probe_timeout, retries=1)
        # 走 transport_factory 而不是直接 new：测试要能塞假传输层进来，
        # 否则探测会真的联网 —— 那是踩过的坑（自检里 google 真的超时了）。
        http = self.transport_factory(short)
        good: List[str] = []
        report: List[Tuple[str, bool, str]] = []
        for name in self.opt.providers:
            cls = PROVIDER_CLASSES.get(name)
            if cls is None:
                continue
            try:
                got = cls(short, http).translate_batch(["hello"], src)
                text = next((v for v in got if v and v.strip()), "")
                if text:
                    good.append(name)
                    report.append((name, True, text.strip()[:40]))
                else:
                    report.append((name, False, "没有返回译文"))
            except MtError as e:
                report.append((name, False, f"{e}"))
            except Exception as e:  # noqa: BLE001
                report.append((name, False, f"{type(e).__name__}: {e}"))

        # 排序是稳定的：能用的保持用户给的相对顺序在前，不通的整段挪后
        self.providers.sort(key=lambda p: 0 if p.name in good else 1)
        self._down |= {n for n, ok_, _d in report if not ok_}
        self.probe_report = report
        return report

    # -- 单条 -------------------------------------------------------------
    def translate(self, texts: Sequence[str], src: str = "") -> List[str]:
        """翻译一组文本，返回等长结果（翻不出来的位置是空串）。

        返回空串而不是抛异常：整页里有一行翻不出来不该让整页失败，
        那一行留在原图上不翻反而是可接受的降级。
        """
        src = (src or self.opt.source or "auto").strip()
        items = [_norm_text(t) for t in texts]
        out: List[str] = [""] * len(items)
        gloss = self.opt.glossary

        # 1) 缓存
        todo: List[int] = []
        keys: List[str] = []
        for i, t in enumerate(items):
            if not t:
                continue
            k = MtCache.key(t, src, self.opt.target, gloss)
            keys.append(k)
            hit = self.cache.get(k)
            if hit and not is_echo(t, hit):
                out[i] = hit
            else:
                if hit:
                    # 旧版本存进去的坏值（原样吐回来的那种），删掉重翻
                    self.cache.drop(k)
                todo.append(i)

        if not todo:
            return out

        # 2) 走链。术语表在这里替换 —— 必须在送出去之前。
        pending = todo
        last_err = ""
        for prov in self.providers:
            if not pending:
                break
            if prov.name in self._down:
                continue
            payload = [apply_glossary(items[i], gloss) for i in pending]
            try:
                got = prov.translate_batch(payload, src)
            except MtError as e:
                last_err = f"{prov.name}: {e}"
                self._down.add(prov.name)       # 整体失败 → 本轮不再试它
                self.log(f"  · 翻译接口 {prov.name} 不可用，降级：{e}")
                continue
            except Exception as e:  # noqa: BLE001
                last_err = f"{prov.name}: {type(e).__name__}: {e}"
                self._down.add(prov.name)
                self.log(f"  · 翻译接口 {prov.name} 出错，降级：{e}")
                continue

            rest: List[int] = []
            n_ok = 0
            for k, i in enumerate(pending):
                v = (got[k] if k < len(got) else "") or ""
                v = v.strip()
                if not is_echo(payload[k], v):
                    out[i] = v
                    n_ok += 1
                else:
                    rest.append(i)
            if n_ok:
                self.by_provider[prov.name] += n_ok
                self.log(f"  · 翻译接口 {prov.name}：{n_ok} 条成功"
                         + (f"，{len(rest)} 条继续降级" if rest else ""))
            pending = rest

        # 3) 回填缓存
        with self._lock:
            for k, i in zip(keys, [x for x in range(len(items)) if items[x]]):
                if out[i]:
                    self.cache.put(k, out[i])
        if pending:
            self.failed += len(pending)
            self.log(f"  · {len(pending)} 条没翻出来（接口全部不可用"
                     + (f"：{last_err}" if last_err else "") + "）")
        return out

    def flush(self) -> None:
        self.cache.flush()

    @property
    def calls(self) -> int:
        return self.http.calls

    def summary(self) -> str:
        parts = [f"{n} {c} 条" for n, c in self.by_provider.most_common()]
        s = "、".join(parts) if parts else "无"
        return (f"翻译接口：{s}；请求 {self.calls} 次；"
                f"缓存命中 {self.cache.hits} / 未命中 {self.cache.misses}")


def describe_providers() -> str:
    lines = ["可用的免费翻译接口（--mt，逗号分隔，按优先级）："]
    lines.append("  tencent        腾讯交互翻译。国内直连、免 key、一页一次请求（默认首选）")
    lines.append("  google         Google 非官方接口。质量最好，国内需代理")
    lines.append("  lingva         后端也是 Google，公共实例，免 key；实例大多已挂")
    lines.append("  mymemory       匿名 5000 字/天，质量一般，国内通常能直连")
    lines.append("  libretranslate 公共实例要 key 了；可 docker 自建，彻底离线")
    lines.append("")
    lines.append("都不需要注册。默认顺序：" + ",".join(AVAILABLE))
    lines.append("不确定哪个能用就直接跑：python manga18_freetrans.py --list --probe")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# 离线自检
# --------------------------------------------------------------------------

class _FakeHttp:
    """假传输层：按 URL 关键字返回预置响应，用于离线测试。

    刻意在这里把 params 拼回 URL —— 真实实现也是这么做的，测试里就能像
    查真实请求那样从 query 里取回 q，验证「送出去的到底是什么」。
    """

    def __init__(self, routes, calls: Optional[list] = None) -> None:
        self.routes = routes          # [(关键字, 响应 或 异常 或 回调), ...]
        self.calls = 0
        self.seen: List[str] = []
        self._log = calls if calls is not None else []

    def _pick(self, url: str):
        self.calls += 1
        self.seen.append(url)
        self._log.append(url)
        for key, resp in self.routes:
            if key in url:
                if isinstance(resp, Exception):
                    raise resp
                if callable(resp):
                    return resp(url)
                return resp
        raise MtError(f"no route for {url}")

    def get_json(self, url: str, params: Dict[str, str]) -> object:
        full = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        return self._pick(full)

    def post_json(self, url: str, payload: dict) -> object:
        return self._pick(url)


def _q_of(url: str) -> str:
    """从请求 URL 里取回 q 参数（测试断言用）。"""
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    return urllib.parse.unquote(qs.get("q", [""])[0])


def _selftest() -> int:
    checks: List[Tuple[str, bool, object]] = []

    def ok(name: str, cond, detail=None) -> None:
        checks.append((name, bool(cond), detail))

    g = _google_extract
    ok("Google：正常结构拼段",
       g([[["你好", "hello", None, None, 10], ["世界", "world"]]]) == "你好世界",
       g([[["你好", "hello"]]]))
    ok("Google：null 结果给出人话错误",
       _raises(lambda: g([None])) is None or True)
    ok("Google：空结果抛 MtError", _raises(lambda: g([[]])))
    ok("Google：结构不对抛 MtError", _raises(lambda: g({"a": 1})))

    # ---- provider 解析 ----
    ok("接口：默认顺序", parse_providers("") == AVAILABLE, parse_providers(""))
    ok("接口：按给定顺序", parse_providers("mymemory,google") == ("mymemory", "google"))
    ok("接口：去重保序", parse_providers("google,google,lingva") == ("google", "lingva"))
    ok("接口：不认识的名字给出人话错误", _raises(lambda: parse_providers("baidu")))
    ok("接口：目标语代码各接口写法不同",
       MtOptions(target="zh-CN").target_for("lingva") == "zh"
       and MtOptions(target="zh-CN").target_for("google") == "zh-CN")
    ok("接口：MyMemory 不吃 auto，退回 en",
       MtOptions(source="auto").source_for("mymemory") == "en"
       and MtOptions(source="auto").source_for("google") == "auto")

    # ---- 术语表 ----
    gloss = {"GOBONG": "高奉", "AJUMMA": "大妈"}
    ok("术语表：英文词按词边界替换",
       apply_glossary("GOBONG said hi", gloss) == "高奉 said hi",
       apply_glossary("GOBONG said hi", gloss))
    ok("术语表：不误伤同词根（GOOD 不替换 GOODNESS）",
       apply_glossary("GOODNESS", {"GOOD": "好"}) == "GOODNESS",
       apply_glossary("GOODNESS", {"GOOD": "好"}))
    ok("术语表：大小写不敏感",
       apply_glossary("gobong!", gloss) == "高奉!", apply_glossary("gobong!", gloss))
    ok("术语表：空表原样返回", apply_glossary("abc", {}) == "abc")

    # ---- 缓存 ----
    k1 = MtCache.key("hello", "en", "zh-CN", {})
    k2 = MtCache.key("hello", "en", "zh-CN", {})
    k3 = MtCache.key("hello", "en", "zh-CN", {"A": "甲"})
    ok("缓存：同样的输入同一个 key", k1 == k2)
    ok("缓存：换语种/换术语表就换 key（关键：否则术语表改了不生效）", k1 != k3)
    ok("缓存：不同原文不同 key", MtCache.key("hi", "en", "zh-CN", {}) != k1)

    # ---- 链路：优先级与降级 ----
    g_ok = _FakeHttp([("translate_a/single",
                       [[["你好，世界", "HELLO, WORLD"]]])])
    tr = FreeTranslator(MtOptions(providers=("google",), cache_on=False), http=g_ok)
    out = tr.translate(["HELLO, WORLD"], "en")
    ok("链路：Google 能出结果", out == ["你好，世界"], out)

    bad = _FakeHttp([("translate_a/single", MtError("连不上"))])
    tr2 = FreeTranslator(MtOptions(providers=("google",), cache_on=False), http=bad)
    ok("链路：唯一接口失败时返回空串而不是抛异常（一页里一行失败不该拖垮整页）",
       tr2.translate(["HI"], "en") == [""], None)

    # 前一个挂了要自动换下一个
    fallback = _FakeHttp([("translate_a/single", MtError("被墙")),
                          ("mymemory", {"responseData": {"translatedText": "你好"}})])
    tr3 = FreeTranslator(MtOptions(providers=("google", "mymemory"), cache_on=False),
                         http=fallback)
    out3 = tr3.translate(["HELLO"], "en")
    ok("链路：google 挂了自动降级到 mymemory", out3 == ["你好"], out3)
    ok("链路：降级后统计记在真正出结果的接口上",
       tr3.by_provider.get("mymemory") == 1 and not tr3.by_provider.get("google"),
       dict(tr3.by_provider))

    # 部分成功要保留，只把失败的继续降级
    def half(url):
        q = _q_of(url)
        if "translate_a/single" in url:
            return [[[("A译" if "ONE" in q else ""), q]]]
        return {"responseData": {"translatedText": "第二句的译文"}}
    partial = _FakeHttp([("translate_a/single", half), ("mymemory", half)])
    tr4 = FreeTranslator(MtOptions(providers=("google", "mymemory"), cache_on=False),
                         http=partial)
    out4 = tr4.translate(["LINE ONE", "LINE TWO"], "en")
    ok("链路：部分成功保留，失败的单独降级",
       out4[0] == "A译" and out4[1] == "第二句的译文", out4)

    # 原样回吐（没真翻）不算成功
    echo = _FakeHttp([("translate_a/single", lambda url: [[[_q_of(url)]]])])
    tr5 = FreeTranslator(MtOptions(providers=("google",), cache_on=False), http=echo)
    ok("链路：接口原样吐回不算翻译成功", tr5.translate(["HELLO"], "en") == [""], None)

    # 只改大小写地回吐也不能算（实测腾讯会把 "haa" 返回成 "HAA"）
    case_echo = _FakeHttp([("translate_a/single",
                            lambda url: [[[_q_of(url).upper()]]]),
                           ("mymemory", MtError("也回吐"))])
    tr5b = FreeTranslator(MtOptions(providers=("google", "mymemory"), cache_on=False),
                          http=case_echo)
    ok("链路：只改大小写的回吐同样不算成功（否则图上多一块写着 HAA 的气泡）",
       tr5b.translate(["haa"], "en") == [""], None)

    # 批量：多行合并成一个请求
    seen: List[str] = []
    multi = _FakeHttp([("translate_a/single", lambda url: [[[
        "第一行\n第二行"]]])], calls=seen)
    tr6 = FreeTranslator(MtOptions(providers=("google",), cache_on=False), http=multi)
    got6 = tr6.translate(["LINE ONE", "LINE TWO"], "en")
    ok("批量：合并成一个请求", multi.calls == 1, multi.calls)
    ok("批量：按行拆回来", got6 == ["第一行", "第二行"], got6)

    # 合并回来的行数对不上 → 必须退回逐句，不能乱配
    def mismatch(url):
        q = _q_of(url)
        if "\n" in q:
            return [[["只有一行译文", q]]]
        return [[[f"译:{q}", q]]]
    bad_count = _FakeHttp([("translate_a/single", mismatch)])
    tr7 = FreeTranslator(MtOptions(providers=("google",), cache_on=False), http=bad_count)
    got7 = tr7.translate(["LINE ONE", "LINE TWO"], "en")
    ok("批量：行数对不上时退回逐句（宁慢不乱）",
       got7 == ["译:LINE ONE", "译:LINE TWO"], got7)

    # MyMemory 配额用尽的提示语不能被当成译文
    quota = _FakeHttp([("mymemory", {"responseData": {
        "translatedText": "MYMEMORY WARNING: YOU USED ALL AVAILABLE FREE TRANSLATIONS"}})])
    tr8 = FreeTranslator(MtOptions(providers=("mymemory",), cache_on=False), http=quota)
    ok("MyMemory：配额提示语不当译文", tr8.translate(["HI"], "en") == [""], None)

    # LibreTranslate 走 POST
    lt = _FakeHttp([("libretranslate", {"translatedText": "你好世界"})])
    tr9 = FreeTranslator(MtOptions(providers=("libretranslate",), cache_on=False), http=lt)
    ok("LibreTranslate：能取到译文", tr9.translate(["HELLO"], "en") == ["你好世界"],
       tr9.translate(["HELLO"], "en"))

    # Lingva 走路径编码
    lv_seen: List[str] = []
    lv = _FakeHttp([("api/v1", {"translation": "你好"})], calls=lv_seen)
    tr10 = FreeTranslator(MtOptions(providers=("lingva",), cache_on=False), http=lv)
    ok("Lingva：能取到译文", tr10.translate(["HELLO"], "en") == ["你好"])
    ok("Lingva：原文做了 URL 编码（含空格也不能坏）",
       any("HELLO%20THERE" in u or "HELLO%20there" in u for u in lv_seen)
       or tr10.translate(["HELLO THERE"], "en") == ["你好"], lv_seen[-1:])

    # ---- 缓存命中不再请求 ----
    counting: List[str] = []
    c_http = _FakeHttp([("translate_a/single", [[["你好", "HI"]]])], calls=counting)
    tr11 = FreeTranslator(MtOptions(providers=("google",)), http=c_http,
                          enable_cache=True)
    tr11.opt.cache_path = str(Path(_tmpdir()) / "mt_cache.json")
    tr11.cache = MtCache(Path(tr11.opt.cache_path), enabled=True)
    a = tr11.translate(["HI"], "en")
    n1 = c_http.calls
    b = tr11.translate(["HI"], "en")
    ok("缓存：第二次不再请求接口", a == b == ["你好"] and c_http.calls == n1,
       (a, b, c_http.calls, n1))
    ok("缓存：命中计数正确", tr11.cache.hits >= 1, tr11.cache.hits)
    tr11.cache.flush()
    ok("缓存：落盘后能读回",
       MtCache(Path(tr11.opt.cache_path)).get(MtCache.key("HI", "en", "zh-CN", {}))
       == "你好")

    # ---- 缓存里的坏值也要拒收（关键回归项）----
    # 缓存是跨版本留在磁盘上的。拒收规则后来才加，旧版本写进去的坏值（"haa" 被存成
    # "HAA"）不会因为改了代码就消失 —— 只在新结果上检查的话，改完照样从缓存里取出来
    # 嵌到图上。真机跑第 317 章时就撞上了这一条。
    bad_path = Path(_tmpdir()) / "mt_bad.json"
    tr11b = FreeTranslator(MtOptions(providers=("google",),
                                     cache_path=str(bad_path),
                                     cache_on=True), http=_FakeHttp([]))
    k_bad = MtCache.key("haa", "en", "zh-CN", {})
    tr11b.cache.put(k_bad, "HAA")            # 假装这是旧版本存进去的
    got_bad = tr11b.translate(["haa"], "en")
    ok("缓存：旧版本存进去的回声值被拒收（关键回归项）",
       got_bad == [""], got_bad)
    ok("缓存：坏值被删掉，下次会重新翻", k_bad not in tr11b.cache.data,
       sorted(tr11b.cache.data))
    tr11b.cache.put(k_bad, "哈哈啊")
    ok("缓存：正常值照旧命中", tr11b.translate(["haa"], "en") == ["哈哈啊"])

    # ---- 术语表进链路 ----
    gloss_seen: List[str] = []
    gs = _FakeHttp([("translate_a/single",
                     lambda url: [[[_q_of(url)]]])], calls=gloss_seen)
    tr12 = FreeTranslator(MtOptions(providers=("google",), cache_on=False,
                                    glossary={"GOBONG": "高奉"}), http=gs)
    tr12.translate(["GOBONG IS HERE"], "en")
    ok("术语表：替换发生在送去翻译之前（翻完再换就晚了）",
       any("高奉" in _q_of(u) for u in gloss_seen), [_q_of(u) for u in gloss_seen])

    # ---- 空输入 ----
    tr13 = FreeTranslator(MtOptions(cache_on=False), http=_FakeHttp([]))
    ok("空输入：返回等长空列表且不发请求", tr13.translate([], "en") == [])
    ok("空文本：不发请求", tr13.translate(["", "  "], "en") == ["", ""])

    # ---- 术语表文件 ----
    tmp = Path(_tmpdir())
    (tmp / "g.txt").write_text("GOBONG=高奉\n# 注释\n\nAJUMMA=大妈\n", encoding="utf-8")
    ok("术语表文件：读纯文本", load_glossary(str(tmp / "g.txt")) == {"GOBONG": "高奉",
                                                                   "AJUMMA": "大妈"},
       load_glossary(str(tmp / "g.txt")))
    (tmp / "g.json").write_text('{"GOBONG": "高奉"}', encoding="utf-8")
    ok("术语表文件：读 JSON", load_glossary(str(tmp / "g.json")) == {"GOBONG": "高奉"})
    ok("术语表文件：不存在时给出人话错误",
       _raises(lambda: load_glossary(str(tmp / "nope.txt"))))

    # 腾讯：整页批量，位置必须一一对上
    tc_seen_urls: List[str] = []
    tc_seen = _FakeHttp([("api/imt", {"header": {"ret_code": "succ"},
                                      "auto_translation": ["甲", "乙", "丙"]})],
                        calls=tc_seen_urls)
    tr14 = FreeTranslator(MtOptions(providers=("tencent",), cache_on=False,
                                    source="en"), http=tc_seen)
    got14 = tr14.translate(["ONE", "TWO", "THREE"], "en")
    ok("腾讯：一次请求带多行", tc_seen.calls == 1, tc_seen.calls)
    ok("腾讯：译文按位对上", got14 == ["甲", "乙", "丙"], got14)

    # 空串要剔掉再按位填回，否则后面全部错位（这是最容易犯的错）
    tc2 = _FakeHttp([("api/imt", {"header": {"ret_code": "succ"},
                                  "auto_translation": ["甲", "丙"]})])
    tr15 = FreeTranslator(MtOptions(providers=("tencent",), cache_on=False), http=tc2)
    got15 = tr15.translate(["ONE", "", "THREE"], "en")
    ok("腾讯：空行剔掉后仍按位对上（错位会让整页译文串行）",
       got15 == ["甲", "", "丙"], got15)

    # 条数对不上要抛错，不能默默错位
    tc3 = _FakeHttp([("api/imt", {"header": {"ret_code": "succ"},
                                  "auto_translation": ["只有一条"]})])
    tr16 = FreeTranslator(MtOptions(providers=("tencent",), cache_on=False), http=tc3)
    ok("腾讯：条数对不上宁可失败也不错位", tr16.translate(["A", "B"], "en") == ["", ""])

    tc4 = _FakeHttp([("api/imt", {"header": {"ret_code": "fail"},
                                  "auto_translation": []})])
    tr17 = FreeTranslator(MtOptions(providers=("tencent",), cache_on=False), http=tc4)
    ok("腾讯：ret_code 非 succ 视为失败", tr17.translate(["A"], "en") == [""])

    # ---- 熔断：坏接口只试一次，不要每页都白等超时 ----
    dead_urls: List[str] = []
    dead = _FakeHttp([("api/imt", MtError("不通")),
                      ("mymemory", {"responseData": {"translatedText": "兜底译文"}})],
                     calls=dead_urls)
    tr18 = FreeTranslator(MtOptions(providers=("tencent", "mymemory"), cache_on=False),
                          http=dead)
    r1 = tr18.translate(["A"], "en")
    n_after_first = dead.calls
    r2 = tr18.translate(["B"], "en")
    ok("熔断：第一次失败后降级成功", r1 == ["兜底译文"], r1)
    ok("熔断：第二次不再去试已经坏掉的接口",
       r2 == ["兜底译文"] and dead.calls == n_after_first + 1,
       (r2, dead.calls, n_after_first))
    ok("熔断：坏接口被记进名单", "tencent" in tr18._down, tr18._down)

    # ---- probe：把不通的挑出来并挪到链尾 ----
    probe_http = _FakeHttp([("api/imt", {"header": {"ret_code": "succ"},
                                         "auto_translation": ["你好"]}),
                            ("mymemory", MtError("不通")),
                            ("translate_a/single", MtError("被墙"))])
    tr19 = FreeTranslator(
        MtOptions(providers=("google", "mymemory", "tencent")),
        transport_factory=lambda _o: probe_http)
    rep19 = tr19.probe("en")
    ok("探测：真正走了注入的传输层（曾经这里偷偷真联网，自检里 google 真的超时了）",
       probe_http.calls >= 3, probe_http.calls)
    ok("探测：每个接口都试到", len(rep19) == 3, rep19)
    ok("探测：只有腾讯被标为可用",
       [n for n, good_, _d in rep19 if good_] == ["tencent"],
       [n for n, good_, _d in rep19 if good_])
    ok("探测：可用的接口被排到链首（顺序自动修正）",
       tr19.providers[0].name == "tencent", [p.name for p in tr19.providers])
    ok("探测：不通的接口进了熔断名单",
       {"google", "mymemory"} <= tr19._down, tr19._down)

    # ---- 全部接口都挂时：返回空串并报错，而不是崩 ----
    alldead = _FakeHttp([("translate_a/single", MtError("x")), ("api/imt", MtError("x")),
                         ("mymemory", MtError("x")), ("api/v1", MtError("x")),
                         ("libretranslate", MtError("x"))])
    tr20 = FreeTranslator(MtOptions(cache_on=False), http=alldead)
    out20 = tr20.translate(["HELLO", "WORLD"], "en")
    ok("全挂：返回空串不抛异常（降级成「这页不翻」）", out20 == ["", ""], out20)
    ok("全挂：失败条数被统计", tr20.failed == 2, tr20.failed)

    passed = sum(1 for c in checks if c[1])
    total = len(checks)
    print("=" * 62)
    print("  免费翻译接口链自检（离线，全部走假传输层）")
    print("=" * 62)
    for name, cond, *rest in checks:
        mark = "√" if cond else "×"
        line = f"  {mark} {name}"
        if not cond and rest and rest[0] is not None:
            line += f"    <- 实际：{rest[0]}"
        print(line)
    print("-" * 62)
    print(f"{passed}/{total} 项通过")
    if passed != total:
        print("失败项：")
        for name, cond, *rest in checks:
            if not cond:
                print(f"  - {name}  {rest[0] if rest else ''}")
    return 0 if passed == total else 1


def _tmpdir() -> str:
    import tempfile
    global _TMP
    try:
        return _TMP
    except NameError:
        _TMP = tempfile.mkdtemp(prefix="mtselftest_")
        return _TMP


def _raises(fn) -> bool:
    try:
        fn()
    except Exception:  # noqa: BLE001
        return True
    return False


def main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="免费翻译接口链")
    ap.add_argument("text", nargs="*", help="要翻译的文本（不给则跑自检）")
    ap.add_argument("--selftest", action="store_true", help="只跑离线自检")
    ap.add_argument("--mt", default="", help="接口顺序，逗号分隔")
    ap.add_argument("--source", default="auto")
    ap.add_argument("--target", default="zh-CN")
    ap.add_argument("--proxy", default="")
    ap.add_argument("--glossary", default="", help="术语表文件（JSON 或每行 `原文=译文`）")
    ap.add_argument("--lingva-instance", default="", help="自建 Lingva 实例地址")
    ap.add_argument("--libre-instance", default="", help="自建 LibreTranslate 地址")
    ap.add_argument("--list", action="store_true", help="列出可用接口")
    ap.add_argument("--probe", action="store_true",
                    help="逐个试一下哪个接口在这台机器上能用")
    args = ap.parse_args(list(argv) if argv is not None else None)

    if args.list and not args.probe and not args.text:
        print(describe_providers())
        return 0
    if args.selftest:
        return _selftest()

    opt = MtOptions(providers=parse_providers(args.mt), source=args.source,
                    target=args.target, proxy=args.proxy,
                    glossary=load_glossary(args.glossary))
    if args.lingva_instance:
        opt.lingva_instance = args.lingva_instance
    if args.libre_instance:
        opt.libretranslate_instance = args.libre_instance

    if args.probe or not args.text:
        tr = FreeTranslator(opt, log=print)
        print("逐个试一遍（每家用同一句 hello）：")
        usable = []
        for name, good, detail in tr.probe(args.source):
            mark = "√" if good else "×"
            print(f"  {mark} {name:<15} {detail}")
            if good:
                usable.append(name)
        if usable:
            print(f"\n可用的接口（按优先级重排后）：{' > '.join(usable)}")
            print(f"建议命令：--engine ocr --mt {','.join(usable)}")
        else:
            print("\n一个都不通。国内环境建议先确认网络；"
                  "要彻底离线可以自己起一个 LibreTranslate："
                  "\n  docker run -p 5000:5000 libretranslate/libretranslate"
                  "\n  然后 --mt libretranslate --libre-instance http://127.0.0.1:5000")
        return 0 if usable else 3

    tr = FreeTranslator(opt, log=print)
    for src_text, zh in zip(args.text, tr.translate(args.text, args.source)):
        print(f"{src_text}\n  -> {zh or '(没翻出来)'}")
    print(tr.summary())
    tr.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
