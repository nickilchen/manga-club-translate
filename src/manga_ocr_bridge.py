# -*- coding: utf-8 -*-
"""manga-ocr 本地汉化服务的客户端与引擎适配（`--engine local`）。

对接的是 https://github.com/nickilchen/manga-ocr 那个 FastAPI 服务：服务侧一条龙做
「PP-OCRv5 识别 → OPUS-MT / NLLB 离线翻译 → 气泡擦除 + 中文回填」。接进来以后，
整章翻译**不需要任何 API 密钥**，也不往外发图。

它和项目里已有的几条路的关系：

| 引擎 | 识别在哪 | 翻译在哪 | 密钥 |
|---|---|---|---|
| vision | 视觉大模型 | 同一个模型 | 要 |
| ocr | 本机 RapidOCR | 免费 MT 接口 | 不要 |
| paddle / ppocr | 在线 OCR | 免费 MT 接口 | 令牌 |
| umi | 本机 Umi-OCR | 免费 MT 接口 | 不要 |
| **local** | **本机 manga-ocr 服务** | **本机 OPUS-MT / NLLB** | **不要** |

和 umi 一样是「本机进程」，失败模式也一样：服务没起来就整章不可用，所以下游沿用了
同一条兜底路径（见 `manga18_translate._ask_page_local`）。

设计约束：**只用标准库**。下载/翻译那两坨代码一直保持「解压即用」，不能因为接了个
本地服务就引入 requests。multipart 表单这里手写，不到 40 行。
"""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

DEFAULT_URL = "http://127.0.0.1:8000"

# 服务端的 /health 里写死的自述，用来在日志里告诉用户「连上的是哪个东西」
_HEALTH_KEYS = ("status", "engine", "rec_model", "translate", "hq_model", "hq_available")

START_HINT = (
    "本地汉化服务没连上。它需要先把 manga-ocr 跑起来：\n"
    "  git clone https://github.com/nickilchen/manga-ocr.git\n"
    "  cd manga-ocr && python3.11 -m venv .venv && source .venv/bin/activate\n"
    "  pip install -r requirements.txt && python download_models.py\n"
    "  python app.py            # 默认 http://127.0.0.1:8000\n"
    "服务起来后 `curl http://127.0.0.1:8000/health` 应返回 status: ok。"
)

# 服务端一页最多花多久：HQ 模式单气泡 2~4 秒、40 气泡要 2~3 分钟，整页给足
DEFAULT_TIMEOUT = 180.0
DEFAULT_MAX_WAIT = 900.0


class BridgeError(RuntimeError):
    """连不上 / 返回不合预期 / 服务端报错。"""


# --------------------------------------------------------------------------
# 参数
# --------------------------------------------------------------------------

@dataclass
class LocalOptions:
    """连服务、以及让服务怎么干活。"""

    url: str = DEFAULT_URL
    timeout: float = DEFAULT_TIMEOUT       # 单次 HTTP 请求超时（秒）
    hq: bool = False                       # 极致精度：VLM 逐气泡精识别（慢很多）
    poll_interval: float = 2.0             # HQ 轮询间隔
    max_wait: float = DEFAULT_MAX_WAIT     # HQ 单页最长等待
    auth: str = ""                         # 放在认证反代后面时用：user:pass
    retries: int = 2
    ocr_lang: str = ""                     # 强制识别语种 ko/ja/zh/en；空=服务端自动检测
    hq_translate: bool = True              # HQ 是否让服务端翻译；False=只回原文交客户端 LLM

    def _lang_query(self) -> str:
        """把强制语种拼成查询参数。兼容 GUI 里的 korean/japanese 写法。"""
        aliases = {"korean": "ko", "kr": "ko", "ko": "ko",
                   "japanese": "ja", "jp": "ja", "ja": "ja",
                   "chinese": "zh", "zh": "zh",
                   "english": "en", "en": "en"}
        lang = aliases.get((self.ocr_lang or "").strip().lower(), "")
        return f"lang={lang}" if lang else ""

    def normalized_url(self) -> str:
        u = (self.url or DEFAULT_URL).strip().rstrip("/")
        if not u.startswith(("http://", "https://")):
            u = "http://" + u
        return u

    def tag(self) -> str:
        """缓存键里代表「这个引擎怎么工作的」那部分。

        地址**不进**摘要：换端口、把服务从本机挪到局域网，识别结果不该变。
        但 hq 与否是真的换了模型，必须进。
        """
        # 语种换了就是换了识别模型，缓存必须分开，否则韩文页会拿到英文页的旧译文
        base = "hq" if self.hq else "fast"
        if self.hq and not self.hq_translate:
            base += "-raw"   # VLM 原文 + 客户端翻译，和服务端自译分开缓存
        query = self._lang_query()
        lang = query.split("=", 1)[1] if query else "auto"
        return f"{base}:{lang}"


# --------------------------------------------------------------------------
# HTTP 小工具
# --------------------------------------------------------------------------

def _encode_multipart(fields: Dict[str, str],
                      files: Sequence[Tuple[str, str, bytes, str]]) -> Tuple[bytes, str]:
    """手写 multipart/form-data。files 是 (字段名, 文件名, 内容, MIME)。"""
    boundary = "----MangaBridge" + uuid.uuid4().hex
    out = bytearray()
    for k, v in (fields or {}).items():
        out += f"--{boundary}\r\n".encode()
        out += f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode()
        out += str(v).encode("utf-8") + b"\r\n"
    for name, filename, data, ctype in files:
        out += f"--{boundary}\r\n".encode()
        out += (f'Content-Disposition: form-data; name="{name}"; '
                f'filename="{filename}"\r\n').encode("utf-8")
        out += f"Content-Type: {ctype}\r\n\r\n".encode()
        out += data + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={boundary}"


def _mime_of(name: str) -> str:
    guess = mimetypes.guess_type(name)[0]
    if guess and guess.startswith("image/"):
        return guess
    ext = Path(name).suffix.lower()
    return {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
            ".webp": "image/webp", ".gif": "image/gif",
            ".bmp": "image/bmp"}.get(ext, "application/octet-stream")


def _server_detail(raw: bytes) -> str:
    """FastAPI 的报错体是 {"detail": ...}，能读就读出来，读不出来就截原文。"""
    try:
        obj = json.loads(raw.decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return raw.decode("utf-8", "replace")[:300].strip()
    if isinstance(obj, dict):
        d = obj.get("detail", obj)
        if isinstance(d, str):
            return d[:300]
        return json.dumps(d, ensure_ascii=False)[:300]
    return str(obj)[:300]


# --------------------------------------------------------------------------
# 客户端
# --------------------------------------------------------------------------

class LocalClient:
    """一个很薄的 HTTP 客户端，只覆盖服务暴露的那几个接口。"""

    def __init__(self, opt: Optional[LocalOptions] = None,
                 log: Optional[Callable[[str], None]] = None) -> None:
        self.opt = opt or LocalOptions()
        self.log = log or (lambda m: None)
        self.base = self.opt.normalized_url()
        handlers: List[urllib.request.BaseHandler] = []
        # 本机服务**不要**走系统代理：很多人开着全局梯子，127.0.0.1 被代理走就再也连不上
        handlers.append(urllib.request.ProxyHandler({}))
        self.opener = urllib.request.build_opener(*handlers)
        self._lock = threading.Lock()
        self.calls = 0
        self.seconds = 0.0

    # -- 底层 ------------------------------------------------------------
    def _headers(self, ctype: str = "") -> dict:
        h = {"Accept": "application/json", "User-Agent": "manga18-bridge/1.0"}
        if ctype:
            h["Content-Type"] = ctype
        auth = (self.opt.auth or "").strip()
        if auth:
            if ":" not in auth:
                auth = auth + ":"
            token = base64.b64encode(auth.encode("utf-8")).decode("ascii")
            h["Authorization"] = "Basic " + token
        return h

    def _request(self, url: str, data: Optional[bytes] = None,
                 ctype: str = "", timeout: Optional[float] = None) -> bytes:
        to = float(timeout if timeout is not None else self.opt.timeout)
        tries = max(1, int(self.opt.retries) + 1)
        last: Optional[Exception] = None
        for attempt in range(1, tries + 1):
            req = urllib.request.Request(url, data=data, headers=self._headers(ctype))
            t0 = time.time()
            try:
                with self.opener.open(req, timeout=to) as resp:
                    body = resp.read()
                with self._lock:
                    self.calls += 1
                    self.seconds += time.time() - t0
                return body
            except urllib.error.HTTPError as e:
                body = b""
                try:
                    body = e.read()
                except Exception:  # noqa: BLE001
                    pass
                detail = _server_detail(body) if body else str(e.reason)
                # 4xx 是我们发错了（或服务端拒绝），重试没意义
                if 400 <= e.code < 500:
                    raise BridgeError(f"服务端拒绝（HTTP {e.code}）：{detail}") from e
                last = BridgeError(f"HTTP {e.code}：{detail}")
                if attempt < tries:
                    time.sleep(min(1.5 * attempt, 5.0))
            except (urllib.error.URLError, socket.timeout, TimeoutError,
                    ConnectionError, OSError) as e:
                reason = getattr(e, "reason", e)
                last = e
                if attempt == 1:
                    self.log(f"  ! 本地汉化服务连接失败（{reason}），重试中…")
                if attempt < tries:
                    time.sleep(min(1.5 * attempt, 5.0))
        raise BridgeError(f"连不上本地汉化服务 {self.base}：{last}")

    # -- 接口 ------------------------------------------------------------
    def health(self, timeout: float = 5.0) -> dict:
        try:
            raw = self._request(self.base + "/health", timeout=timeout)
        except BridgeError:
            raise
        try:
            obj = json.loads(raw.decode("utf-8", "replace"))
        except Exception as e:  # noqa: BLE001
            raise BridgeError(f"/health 返回的不是 JSON：{e}") from e
        if not isinstance(obj, dict) or str(obj.get("status", "")).lower() != "ok":
            raise BridgeError(f"服务在，但状态不是 ok：{obj}")
        return obj

    def describe(self) -> str:
        h = self.health()
        bits = [f"服务 {self.base}"]
        for k in _HEALTH_KEYS:
            v = h.get(k)
            if v and k != "status":
                bits.append(f"{k}={v}")
        return "，".join(bits)

    def recognize(self, data: bytes, name: str = "page.jpg",
                  want_image: bool = False,
                  on_wait: Optional[Callable[[str], None]] = None) -> dict:
        """标准模式：POST /ocr。返回服务端原始 JSON（必要时把 image_base64 解成 bytes）。"""
        body, ctype = _encode_multipart(
            {}, [("file", name, data, _mime_of(name))])
        qs = (["render=1"] if want_image else [])
        if self.opt._lang_query():
            qs.append(self.opt._lang_query())
        q = ("?" + "&".join(qs)) if qs else ""
        raw = self._request(self.base + "/ocr" + q, body, ctype)
        obj = self._parse_result(raw)
        if want_image and obj.get("image_base64"):
            try:
                obj["image_bytes"] = base64.b64decode(obj["image_base64"])
            except Exception as e:  # noqa: BLE001
                self.log(f"  · 服务端汉化图解码失败：{e}")
        return obj

    def recognize_hq(self, data: bytes, name: str = "page.jpg",
                     want_image: bool = False,
                     on_wait: Optional[Callable[[str], None]] = None) -> dict:
        """极致精度：POST /ocr/hq 拿 task_id，再轮询。"""
        body, ctype = _encode_multipart(
            {}, [("file", name, data, _mime_of(name))])
        qs = (["render=1"] if want_image else [])
        if not self.opt.hq_translate:
            qs.append("translate=0")
        if self.opt._lang_query():
            qs.append(self.opt._lang_query())
        q = ("?" + "&".join(qs)) if qs else ""
        raw = self._request(self.base + "/ocr/hq" + q, body, ctype,
                            timeout=max(30.0, float(self.opt.timeout)))
        head = self._parse_result(raw)
        tid = head.get("task_id")
        if not tid:
            raise BridgeError(f"/ocr/hq 没给 task_id：{head}")

        deadline = time.time() + max(30.0, float(self.opt.max_wait))
        last_stage = ""
        while True:
            if time.time() > deadline:
                raise BridgeError(
                    f"极致精度任务 {tid} 超时（已等 {self.opt.max_wait:.0f}s）。"
                    f"可以把 --local-hq-timeout 调大，或关掉 --local-hq 用标准模式。")
            time.sleep(max(0.3, float(self.opt.poll_interval)))
            raw = self._request(f"{self.base}/ocr/hq/{tid}", timeout=30.0)
            st = self._parse_result(raw)
            status = str(st.get("status") or "").lower()
            if status == "error":
                raise BridgeError(f"极致精度任务失败：{st.get('error')}")
            if status == "done":
                res = st.get("result") or {}
                if not isinstance(res, dict):
                    raise BridgeError(f"任务结果格式不对：{type(res).__name__}")
                if want_image and res.get("image_base64"):
                    try:
                        res["image_bytes"] = base64.b64decode(res["image_base64"])
                    except Exception as e:  # noqa: BLE001
                        self.log(f"  · 服务端汉化图解码失败：{e}")
                return res
            stage = f"{st.get('stage') or status} {st.get('done')}/{st.get('total')}"
            if on_wait and stage != last_stage:
                on_wait(stage)
                last_stage = stage

    def hanify(self, data: bytes, name: str = "page.jpg") -> bytes:
        """只要汉化图：POST /ocr/hanify，返回 JPEG 字节。"""
        body, ctype = _encode_multipart(
            {}, [("file", name, data, _mime_of(name))])
        return self._request(self.base + "/ocr/hanify", body, ctype)

    @staticmethod
    def _parse_result(raw: bytes) -> dict:
        try:
            obj = json.loads(raw.decode("utf-8", "replace"))
        except Exception as e:  # noqa: BLE001
            raise BridgeError(f"服务返回的不是 JSON：{e}") from e
        if not isinstance(obj, dict):
            raise BridgeError(f"服务返回的 JSON 不是对象：{type(obj).__name__}")
        if obj.get("success") is False:
            raise BridgeError(f"服务处理失败：{obj.get('error') or obj}")
        return obj


# --------------------------------------------------------------------------
# 结果转换
# --------------------------------------------------------------------------

Box = Tuple[int, int, int, int]
Row = Tuple[Box, str, str]          # (框, 原文, 译文)


def _box_of(raw, size: Optional[Tuple[int, int]] = None) -> Optional[Box]:
    """把服务端的 box 变成 (x0,y0,x1,y1)。

    服务端给的是**像素坐标的两个角点**：`[[x0,y0],[x1,y1]]`。
    早期版本给过四角点，也兼容一下 —— 反正取 min/max 就对了。
    """
    if not raw or not isinstance(raw, (list, tuple)):
        return None
    pts: List[Tuple[float, float]] = []
    try:
        for p in raw:
            if isinstance(p, (list, tuple)) and len(p) >= 2:
                pts.append((float(p[0]), float(p[1])))
            elif isinstance(p, (int, float)):
                continue
        if len(pts) < 2:
            # 扁平四元组 [x0,y0,x1,y1]
            flat = [float(v) for v in raw if isinstance(v, (int, float))]
            if len(flat) == 4:
                pts = [(flat[0], flat[1]), (flat[2], flat[3])]
            else:
                return None
    except (TypeError, ValueError):
        return None
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    x0, x1 = sorted((min(xs), max(xs)))
    y0, y1 = sorted((min(ys), max(ys)))
    if size:
        w, h = size
        x0, x1 = max(0.0, min(x0, w)), max(0.0, min(x1, w))
        y0, y1 = max(0.0, min(y0, h)), max(0.0, min(y1, h))
    if x1 - x0 < 4 or y1 - y0 < 4:
        return None
    return (int(x0), int(y0), int(x1), int(y1))


def result_to_rows(obj: dict, size: Optional[Tuple[int, int]] = None,
                   keep_sfx: bool = True, allow_no_zh: bool = False) -> List[Row]:
    """服务端 JSON → [(box, text, zh)]。

    默认只保留**有译文**的块：没有译文的留在原图上更好看，硬翻反而毁图。
    allow_no_zh=True 时保留无译文块（zh 留空），供客户端更强的翻译引擎来翻。
    """
    rows: List[Row] = []
    for b in obj.get("bubbles") or []:
        if not isinstance(b, dict):
            continue
        box = _box_of(b.get("box"), size)
        if not box:
            continue
        text = str(b.get("text") or "").strip()
        zh = str(b.get("translated") or "").strip()
        if not text or (not zh and not allow_no_zh):
            continue
        kind = str(b.get("kind") or "bubble")
        if not keep_sfx and kind in ("sfx", "sound"):
            continue
        rows.append((box, text, zh))
    return rows


# --------------------------------------------------------------------------
# 引擎：给 manga18_translate 用的那层壳
# --------------------------------------------------------------------------

class LocalEngine:
    """`read_page()` 的返回契约和项目里其它识别引擎保持一致，方便复用下游。

    别的引擎返回「只认了字」，翻译交给免费接口；这个引擎的译文是服务端一起给的，
    所以它返回的块直接带 zh —— 下游拿到就能嵌字。
    """

    def __init__(self, opt: Optional[LocalOptions] = None,
                 log: Optional[Callable[[str], None]] = None) -> None:
        self.opt = opt or LocalOptions()
        self.log = log or (lambda m: None)
        self.client = LocalClient(self.opt, log=self.log)
        self._checked = False
        self.pages = 0
        self.hq_pages = 0

    # -- 探活 ------------------------------------------------------------
    def check(self) -> str:
        """连一次 /health。连不上就抛出带操作指引的 BridgeError。"""
        try:
            info = self.client.describe()
        except BridgeError as e:
            raise BridgeError(f"{e}\n\n{START_HINT}") from e
        self._checked = True
        return info

    def probe(self, image: Optional[bytes] = None,
              name: str = "probe.jpg") -> dict:
        """真跑一页。image 为空时造一张白底黑字的图，验证「识别+翻译+出图」全链路。"""
        self.check()
        if image is None:
            image = _probe_image()
            name = "probe.png"
        t0 = time.time()
        res = self.read_page_bytes(image, name, want_image=True)
        return {
            "elapsed": round(time.time() - t0, 2),
            "lang": res[0], "blocks": len(res[1]),
            "image": bool(res[3]),
            "sample": [r[2] for r in res[1][:3]],
        }

    # -- 读一页 ----------------------------------------------------------
    def read_page_bytes(self, data: bytes, name: str = "page.jpg",
                        keep_sfx: bool = True,
                        size: Optional[Tuple[int, int]] = None,
                        want_image: bool = False
                        ) -> Tuple[str, List[Row], int, Optional[bytes]]:
        """返回 (lang, rows, slices, 服务端汉化图)。

        网络异常一律抛 BridgeError，让上游决定是兜底还是整章失败 ——
        这里不吞异常，吞了就成了「静默降级」，用户只会看到一页页白图。
        """
        if not self._checked:
            self.check()
        obj: dict
        if self.opt.hq:
            obj = self.client.recognize_hq(
                data, name, want_image=want_image,
                on_wait=lambda s: self.log(f"    HQ {s}"))
            self.hq_pages += 1
        else:
            obj = self.client.recognize(data, name, want_image=want_image)
        self.pages += 1
        lang = str(obj.get("lang") or "").strip().lower() or "en"
        rows = result_to_rows(obj, size, keep_sfx=keep_sfx,
                              allow_no_zh=(self.opt.hq and not self.opt.hq_translate))
        return lang, rows, int(obj.get("slices") or 1), obj.get("image_bytes")

    def read_page(self, path: Path, keep_sfx: bool = True,
                  size: Optional[Tuple[int, int]] = None,
                  want_image: bool = False
                  ) -> Tuple[str, List[Row], int, Optional[bytes]]:
        p = Path(path)
        try:
            data = p.read_bytes()
        except OSError as e:
            raise BridgeError(f"读不了图片 {p}：{e}") from e
        return self.read_page_bytes(data, p.name, keep_sfx=keep_sfx,
                                    size=size, want_image=want_image)

    def summary(self) -> str:
        if not self.pages:
            return ""
        mode = "极致精度" if self.opt.hq else "标准"
        return (f"manga-ocr（{mode}）：{self.pages} 页，"
                f"请求 {self.client.calls} 次，网络等待 {self.client.seconds:.0f}s")


# --------------------------------------------------------------------------
# 自检用的小图
# --------------------------------------------------------------------------

def _probe_image() -> bytes:
    """造一张 480x260 的白底黑字图，用来验证链路。没 Pillow 就退化成纯 PNG 色块。"""
    try:
        from PIL import Image, ImageDraw, ImageFont
        im = Image.new("RGB", (480, 260), (255, 255, 255))
        dr = ImageDraw.Draw(im)
        try:
            font = ImageFont.truetype(
                "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 34)
        except Exception:  # noqa: BLE001
            font = ImageFont.load_default()
        dr.rectangle((10, 10, 469, 249), outline=(0, 0, 0), width=2)
        dr.text((46, 110), "Hello, this is a test.", fill=(0, 0, 0), font=font)
        import io
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        return buf.getvalue()
    except ImportError:
        import zlib
        w, h = 8, 8
        raw = b"".join(b"\x00" + bytes([255, 255, 255] * w) for _ in range(h))

        def chunk(tag: bytes, payload: bytes) -> bytes:
            return (len(payload).to_bytes(4, "big") + tag + payload
                    + zlib.crc32(tag + payload).to_bytes(4, "big"))

        return (b"\x89PNG\r\n\x1a\n"
                + chunk(b"IHDR", w.to_bytes(4, "big") + h.to_bytes(4, "big")
                        + bytes([8, 2, 0, 0, 0]))
                + chunk(b"IDAT", zlib.compress(raw))
                + chunk(b"IEND", b""))
