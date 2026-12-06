# -*- coding: utf-8 -*-
"""Umi-OCR 本地识别引擎 —— 第五个引擎。

用法：
    # 先启动 Umi-OCR（解压即用，HTTP 服务默认开在 1224 端口）
    python manga18_dl.py translate <目录> --engine umi

`Umi-OCR <https://github.com/hiroi-sora/Umi-OCR>`_ 是一个**免费、开源、纯离线**的
OCR 软件（Windows7 x64 / Linux x64，解压即用），自带 PaddleOCR-json / RapidOCR-json
两个引擎插件，并暴露一个本地 HTTP 服务（**默认 `http://127.0.0.1:1224`**）。

和另外四个引擎的关系：

| | vision | ocr | paddle | ppocr | umi（本模块） |
|---|---|---|---|---|---|
| 认字 | 视觉模型 | 本机 ONNX | 百度在线 VLM | 百度在线 PP-OCR | **本机 Umi-OCR 进程** |
| 位置 | 模型给框 | 行级框 | 区域框 | 行级框 | **行级框** |
| 花钱 | 要 Key | 零 | 零 | 零 | **零** |
| 联网 | 要 | 不要 | 要 | 要 | **不要**（只连本机 1224） |
| 要装东西 | 不用 | rapidocr | 不用 | 不用 | **Umi-OCR 本体** |

## 为什么值得单独做一个引擎

`ocr` 引擎（RapidOCR）只自带中英模型，韩/日要自己下 ONNX 到 `models/`。而 Umi-OCR
本体就带多语言库（简中/繁中/日/韩/俄），换个 `ocr.language` 就能认，还能在它的
GUI 里直接调参、看识别效果。它同时是「想先在没有 Python 环境的机器上验一下识别
效果」的捷径。所以这条路的价值是**多语种 + 可视化调参 + 不依赖 Python 环境**。

## 接口契约（踩过的地方都标了）

```http
POST /api/ocr          {"base64": "<无前缀 base64>", "options": {...}}
  → {"code": 100, "data": [{"text": "…", "score": 0.998,
                            "box": [[x,y],[x,y],[x,y],[x,y]], "end": "\n"}],
     "time": 0.31, "timestamp": 1758…}
GET  /api/ocr/get_options   # 参数定义 + 默认值（用来探活最省事）
```

- **`code` 的语义**：`100` 成功；**`101` 是「图中无文本」，不是错误**；
  其余都是失败，此时 `data` 是**错误原因字符串**（不是列表）。
  「101 当失败抛错」和「失败当 101 静默吞掉」两边都是坑，所以这条在自检里两侧都断言。
- **`box` 是四个角的点 `[左上, 右上, 右下, 左下]`**，不是 `[x0,y0,x1,y1]`。
  取外接矩形（`min/max`）即可 —— 我们整个下游要的都是 bbox。
- **一定要显式传 `data.format="dict"`**：`text` 模式只回一整串文本，没有坐标，
  嵌字就无从谈起。而且这个键**在合并用户参数之后要再钉一次**，别让用户的
  `--umi-options` 把它改成 `text`（改了以后成块会全部变成 0 块，且不报错）。
- **`tbpu.parser` 要设成 `"none"`**：Umi 自带一套「排版解析」（按自然段换行、多栏
  排序）。我们下游自己做气泡聚合，让它先按自己的理解排一遍只会把行序打乱、
  还给每行塞 `end` 结束符。原始输出最可控。
- **返回值里的真换行会破坏 JSON**：接口把非 ASCII 转成 `\\uXXXX`，但段落结构用的
  是转义换行 `\\n`；某些 HTTP 库会把请求结果字符串里的 `\\n` 变成**真换行**。
  这时直接 `json.loads` 会失败 → 先按原样解析，失败再把真换行转回转义换行重试。
- **并发很差**：官方文档明说「对并发支持较差，尽量不要并发调用」，长时间连续调用
  还会偶发 `ECONNREFUSED`。所以本模块**在引擎内部串行**（一把锁），并把
  `ECONNREFUSED` 当**可重试**错误处理。翻译层的 `--workers` 再大，这里也只发一个
  请求 —— 这不是保守，是照文档办事。
- 端口默认 `1224`，可在 Umi 的「全局设置」里改；默认只监听本机。

## 粒度是「行级」⇒ 必须做气泡聚合

和 `ocr` / `ppocr` 一样（不是 `paddle` 那种「一个气泡一个框」）。所以本模块复用
`manga18_ocr.group_lines`，阈值/去重/join 规则全部共用一套 —— 换个引擎不该让
同一句话变样。

## 切片

## 切片：**默认不切**

这是个实测结论，不是想当然：长条漫通常必须先切片（检测模型会把长边缩到自己的
上限，16000px 的条漫缩完文字就没了），但 Umi 这边**我们把 `ocr.limit_side_len`
显式设成了 999999（不缩边）**，检测器拿到的本来就是原分辨率的整页 —— 再切成
小段只是白白多打几次接口。

第 317 章 5 页对照（720×4727）：

| | 成块 | 请求次数 | 耗时 |
|---|---|---|---|
| 切片 1200 | 25 | 22 | 10.3s |
| **整页送（默认）** | **25** | **5** | **8.3s** |

**块数完全一样**，请求少 4 倍、还更快。少打接口本身就是收益 —— Umi 的并发天生差
（官方文档明说尽量不要并发调用），请求数就是风险数。

反过来，`limit_side_len` 用 Umi 自己的默认值 960 会灾难性掉字：同一页 19 行变 11 行，
**画面上的拟声词全丢**（`Smack`/`say`/`Maa` 那些）。所以这个值必须由我们钉死。

只有页高特别离谱（几万像素）时才需要显式给一个 `--umi-slice-h` 打开切片，那时才会
用到 Pillow 来裁图（会给一句人话）。**默认这条路上完全不碰 Pillow**，所以
`--engine umi` 在不装 Pillow 的解释器上也能跑完纯文本模式。
"""
from __future__ import annotations

import base64
import json
import os
import struct
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from manga18_ocr import (LineBox, OcrBlock, OcrOptions, detect_lang, group_lines,
                         is_watermark)
# plan_slices / _is_clipped 是「切片」这件事的唯一实现。在线引擎不切片所以用不上，
# 但 umi 和本地 ocr 一样要切 —— 抄一份必然和本地引擎的行为漂移，所以直接复用。
from manga18_ocr import _is_clipped, plan_slices

DEFAULT_URL = "http://127.0.0.1:1224"
OCR_PATH = "/api/ocr"
OPTIONS_PATH = "/api/ocr/get_options"

CODE_OK = 100        # 识别成功
CODE_EMPTY = 101     # 图中无文本 —— 这不是失败，别抛错

# `ocr.language` 的真实取值是**模型文件路径**（`models/config_en.txt`），
# 但没人愿意手写这个。下面两张表做「人话 → 路径」的翻译，**只做辅助**：
# 最终认不认，以服务端 get_options 里 `ocr.language.optionsList` 给的为准
# （不同版本的 Umi 带的模型库不一样），所以别名解析不出来时报错会列出真实可选值。
#
# _LANG_ALIASES：从「路径里那段短名」出发，列出还应该接受哪些写法。
_LANG_ALIASES: Dict[str, Tuple[str, ...]] = {
    "chinese": ("zh", "ch", "cn", "chinese", "中文", "简体", "简体中文", "简体中文",
                "chi_sim"),
    "en": ("en", "eng", "english", "英文", "英语"),
    "chinese_cht": ("cht", "zh-hant", "zht", "traditional", "繁体", "繁体中文",
                    "繁體", "繁體中文", "chi_tra"),
    "japan": ("ja", "jp", "japan", "japanese", "日文", "日语", "日本語"),
    "korean": ("ko", "kr", "korean", "韩文", "韩语", "한국어"),
    "cyrillic": ("ru", "rus", "cyrillic", "russian", "俄文", "俄语", "русский"),
}

# _LANG_HINTS：用户写的别名 → 短名。用来兜「短名和别名对不上」的情况，
# 例如有人写 `zh`，而服务端的路径是 `config_chinese.txt`（短名是 chinese）。
_LANG_HINTS: Dict[str, str] = {
    alias: short for short, aliases in _LANG_ALIASES.items() for alias in aliases}


class UmiError(RuntimeError):
    """接口/进程层面的失败。消息要能直接给用户看。"""


# --------------------------------------------------------------------------
# 纯逻辑层：解析返回值、组装参数 —— 不联网、可离线自检
# --------------------------------------------------------------------------

NO_SERVER_MSG = (
    "连不上 Umi-OCR 的本地服务（{url}）。请确认：\n"
    "  1. 已经启动 Umi-OCR（解压后双击 Umi-OCR.exe；Linux 下跑 umi-ocr.sh）；\n"
    "  2. 「全局设置 → 高级」里勾上了「允许 HTTP 服务」（默认是开的）；\n"
    "  3. 端口和这里一致（默认 1224，可在全局设置里看到）。\n"
    "  也可以换成本机识别的其它引擎：--engine ocr（不用额外装程序）")


def _tiny_png(w: int = 240, h: int = 90, rgb=(255, 255, 255)) -> bytes:
    """标准库手搓一张纯色 PNG。

    `--probe-umi` 要**真跑一次识别**才敢说链路通（拿到参数定义只证明进程活着）。
    而造这张测试图不该反过来要求 Pillow —— 默认不切片时整条识别路径本来就不需要
    Pillow，探活没理由比它更苛刻。纯色图识别出 0 行是正常的，它验的是
    「提交 → 解析返回值（含 101 分支）」这条链路。
    """
    import zlib

    row = b"\x00" + bytes(rgb) * w        # 每行前面那个 0 是 filter type
    body = zlib.compress(row * h, 6)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", body) + chunk(b"IEND", b""))


def _endpoints(url: str) -> Tuple[str, str]:
    """把用户给的地址规范成 (识别接口, 参数查询接口)。

    容忍两种写法：给服务根地址（`http://127.0.0.1:1224`）或直接给全路径
    （`http://127.0.0.1:1224/api/ocr`）。写成后者的人一般是照着文档抄的，
    不能再给他拼一次 `/api/ocr`。
    """
    base = (url or DEFAULT_URL).strip().rstrip("/")
    if not base:
        base = DEFAULT_URL
    if base.endswith(OCR_PATH):
        return base, base + "/get_options"
    return base + OCR_PATH, base + OPTIONS_PATH


def quad_to_box(quad) -> Optional[Tuple[int, int, int, int]]:
    """Umi 的四角点 → (x0,y0,x1,y1)。

    它给的是**顺时针四个角 `[左上, 右上, 右下, 左下]`**，不是 `x0y0x1y1`。
    直接当下标读会把「右上角的 y」当成「右下角的 x」。我们的下游一律吃 bbox，
    所以取外接矩形 —— 倾斜的框会略微放大，但这比拿错坐标好得多。
    """
    if not isinstance(quad, (list, tuple)) or len(quad) < 4:
        return None
    xs: List[float] = []
    ys: List[float] = []
    for pt in quad:
        if not isinstance(pt, (list, tuple)) or len(pt) < 2:
            return None
        try:
            xs.append(float(pt[0]))
            ys.append(float(pt[1]))
        except (TypeError, ValueError):
            return None
    if not xs or not ys:
        return None
    x0, y0 = int(round(min(xs))), int(round(min(ys)))
    x1, y1 = int(round(max(xs))), int(round(max(ys)))
    if x1 - x0 < 2 or y1 - y0 < 2:
        return None
    return (x0, y0, x1, y1)


def lines_from_payload(payload) -> List[LineBox]:
    """一页的返回体 → 行框。**区分「无文本」和「失败」**。

    · `code == 101`（无文本）→ 返回空列表，**不抛错**：整页没字是合法结果。
    · `code != 100/101` → 抛错，消息带上服务端给的原因。这里静默返回空列表
      就等于「这一页悄悄不翻了」，而日志里什么都看不出来。
    · `code == 100` 但 `data` 不是列表 → 也抛错（说明 `data.format` 没生效，
      拿不到坐标就等于整页白翻，宁可炸出来）。
    """
    if not isinstance(payload, dict):
        raise UmiError(f"接口返回的不是字典：{str(payload)[:160]}")
    code = payload.get("code")
    data = payload.get("data")
    try:
        code_i = int(code)
    except (TypeError, ValueError):
        raise UmiError(f"接口没给状态码 code：{str(payload)[:160]}") from None

    if code_i == CODE_EMPTY:
        return []
    if code_i != CODE_OK:
        why = data if isinstance(data, str) else json.dumps(
            data, ensure_ascii=False)[:200]
        raise UmiError(f"Umi-OCR 识别失败（code={code_i}）：{why}")

    if isinstance(data, str):
        raise UmiError(
            "Umi-OCR 只回了纯文本、没有坐标 —— `data.format` 没生效成 dict，"
            f"没法嵌字。返回片段：{data[:120]!r}")
    if not isinstance(data, list):
        raise UmiError(f"识别结果格式不认识：{str(data)[:160]}")

    out: List[LineBox] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        box = quad_to_box(item.get("box"))
        if box is None:
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        try:
            score = float(item.get("score", 1.0))
        except (TypeError, ValueError):
            score = 1.0
        out.append(LineBox(box=box, text=text, score=score))
    return out


def page_lang(lines: Sequence[LineBox]) -> str:
    """整页文字拼一起判语种 —— 短文本逐条判会乱跳（"AH!" 判不出语种）。"""
    return detect_lang(" ".join(l.text for l in lines if l.text))


def clamp_to_page(lines: Sequence[LineBox], w: int, h: int) -> List[LineBox]:
    """夹到画面内。夹完不成矩形的丢掉。

    `w`/`h` 为 0（尺寸没探出来）时**原样返回** —— 没有画幅就没法夹，
    硬夹成 0 会把所有框都夹没。
    """
    if w <= 0 or h <= 0:
        return list(lines)
    out: List[LineBox] = []
    for ln in lines:
        x0, y0, x1, y1 = (int(v) for v in ln.box)
        x0, y0 = max(0, min(x0, w - 1)), max(0, min(y0, h - 1))
        x1, y1 = min(w, max(x1, 1)), min(h, max(y1, 1))
        if x1 - x0 < 2 or y1 - y0 < 2:
            continue
        out.append(LineBox(box=(x0, y0, x1, y1), text=ln.text, score=ln.score))
    return out


def offset_lines(lines: Sequence[LineBox], dy: int) -> List[LineBox]:
    """把「切片内坐标」搬回整页。dy 就是这个切片的顶边 y。

    单独抽成纯函数是为了能在离线自检里验 —— 这一步算错的表现是**译文整体
    上移/下移一个切片的高度**，识别结果看着完全正常，只有图上位置不对。
    这类「静默错位」不靠断言盯着就查不出来。
    """
    if not dy:
        return list(lines)
    return [LineBox(box=(ln.box[0], ln.box[1] + dy,
                         ln.box[2], ln.box[3] + dy),
                    text=ln.text, score=ln.score) for ln in lines]



def image_size(data: bytes) -> Optional[Tuple[int, int]]:
    """从文件头读图片尺寸（**只用标准库**）。

    为什么不用 Pillow：不切片时我们连 Pillow 都不该依赖（那样无 Pillow 的
    解释器也能跑 `--engine umi` 的纯文本模式）。认不出来的格式返回 None，
    调用方就当「尺寸未知」处理 —— 未知只是不做越界夹紧，不影响识别。
    """
    # 最短护栏：挡纯乱码。只按最短的那个格式（GIF 的 LSD 到第 13 字节）留余量，
    # 别定太高 —— 定成 16 会把结构合法的小 GIF 也一起拒掉，而那属于"读不出来"。
    if not data or len(data) < 10:
        return None
    # PNG：IHDR 紧跟在 8 字节签名 + 4 字节长度 + 4 字节类型之后
    if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        try:
            w, h = struct.unpack(">II", data[16:24])
            return (int(w), int(h)) if w and h else None
        except struct.error:
            return None
    # GIF：逻辑屏幕宽高是 little-endian
    if data[:6] in (b"GIF87a", b"GIF89a"):
        try:
            w, h = struct.unpack("<HH", data[6:10])
            return (int(w), int(h)) if w and h else None
        except struct.error:
            return None
    # BMP
    if data[:2] == b"BM":
        try:
            w, h = struct.unpack("<ii", data[18:26])
            return (int(abs(w)), int(abs(h))) if w and h else None
        except struct.error:
            return None
    # JPEG：扫 SOF 段（0xC0~0xCF，跳过 C4/C8/CC）
    if data[:2] == b"\xff\xd8":
        i = 2
        n = len(data)
        while i + 9 < n:
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            try:
                seg_len = struct.unpack(">H", data[i + 2:i + 4])[0]
            except struct.error:
                return None
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                try:
                    h, w = struct.unpack(">HH", data[i + 5:i + 9])
                    return (int(w), int(h)) if w and h else None
                except struct.error:
                    return None
            i += 2 + max(2, seg_len)
    return None


# --------------------------------------------------------------------------
# 传输层（可注入替身，自检不联网）
# --------------------------------------------------------------------------

class HttpTransport:
    """JSON over HTTP。连不上时给「怎么启动 Umi-OCR」的人话，而不是 URLError 栈。"""

    # 官方文档明说：长时间连续调用会偶发 ECONNREFUSED，重试即可。
    RETRYABLE = ("ECONNREFUSED", "Connection refused", "10061",
                 "timed out", "timeout", "ConnectionReset", "10054")

    def __init__(self, opt: "UmiOptions") -> None:
        self.opt = opt
        self.calls = 0
        handlers: List[urllib.request.BaseHandler] = []
        if opt.proxy:
            handlers.append(urllib.request.ProxyHandler(
                {"http": opt.proxy, "https": opt.proxy}))
        else:
            # 本地回环**不要**走系统代理：走代理常常直接连不上 1224。
            handlers.append(urllib.request.ProxyHandler({}))
        self._opener = urllib.request.build_opener(*handlers)

    def _send(self, url: str, body: Optional[bytes]) -> bytes:
        last: Optional[Exception] = None
        for attempt in range(max(1, self.opt.retries)):
            req = urllib.request.Request(
                url, data=body, method="POST" if body is not None else "GET")
            req.add_header("Content-Type", "application/json")
            req.add_header("User-Agent", "manga18-umi/1.0")
            try:
                with self._opener.open(req, timeout=self.opt.timeout) as resp:
                    raw = resp.read()
                self.calls += 1
                return raw
            except urllib.error.HTTPError as e:
                detail = ""
                try:
                    detail = e.read()[:200].decode("utf-8", "replace")
                except Exception:  # noqa: BLE001
                    pass
                last = UmiError(f"HTTP {e.code} {e.reason}：{detail}")
                if 400 <= e.code < 500:
                    raise last          # 客户端错误，重试没意义
            except (urllib.error.URLError, OSError, TimeoutError) as e:
                last = e
            if attempt + 1 < max(1, self.opt.retries):
                time.sleep(min(0.5 * (attempt + 1), 2.0))
        if isinstance(last, UmiError):
            raise last
        raise UmiError(NO_SERVER_MSG.format(url=self.opt.url)
                       + f"\n（底层错误：{type(last).__name__}: {last}）")

    def post_ocr(self, ocr_url: str, payload: dict) -> object:
        return _loads(self._send(
            ocr_url, json.dumps(payload).encode("utf-8")))

    def get_options(self, options_url: str) -> object:
        return _loads(self._send(options_url, None))


def _loads(raw: bytes) -> object:
    """解析返回体。**真换行要能救回来**。

    接口用转义换行 `\\n` 表达段落结构，但部分 HTTP 库会把结果字符串里的
    `\\n` 变成**真换行**，这时 `json.loads` 直接失败。所以先按原样解析，
    失败再把真换行转回转义换行重试 —— 顺序不能反：Umi 的响应体是单行的，
    所以「存在真换行」本身就说明它只可能出现在字符串内部，转义回去是对的；
    但先按原样试一次更稳（将来它要改成多行美化输出也不至于被我们转坏）。
    """
    text = raw.decode("utf-8", "replace")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    try:
        return json.loads(text.replace("\r\n", "\\n").replace("\n", "\\n"))
    except json.JSONDecodeError as e:
        raise UmiError(f"接口返回的不是合法 JSON：{text[:160]!r}") from e


# --------------------------------------------------------------------------
# 引擎
# --------------------------------------------------------------------------

@dataclass
class UmiOptions:
    """引擎参数。识别相关的阈值直接复用 OcrOptions 的语义，别在两处各定一套。"""
    url: str = DEFAULT_URL
    language: str = ""           # 透传给 ocr.language（两个插件的取值不同，见模块说明）
    options_json: str = ""       # 额外参数（JSON 字符串），最后合并
    min_score: float = 0.5       # 识别置信度下限（和本地引擎同口径）
    min_chars: int = 2
    drop_watermark: bool = True
    extra_watermarks: str = ""
    gap_ratio: float = 0.85
    x_overlap: float = 0.35
    timeout: float = 120.0       # Umi 冷启动/大图会慢，默认给宽一点
    retries: int = 3
    proxy: str = ""
    # 切片：**默认不切**（0 表示不切），整页送。
    # 实测（第 317 章 720×4727，5 页对照）：切片 1200 得到 25 块/22 次请求/10.3s；
    # 整页送也是 25 块/5 次请求/8.3s —— **块数一样、请求少 4 倍、还更快**。
    # 原因是我们把 limit_side_len 设成了 999999（不缩边），检测器看到的本来就是
    # 原分辨率的整页，再切成小段只是白白多打几次接口；而 Umi 的并发本就差
    # （官方文档明说尽量不要并发调用），少打接口本身就是降低风险。
    # 顺带一个好处：不切片就**完全不需要 Pillow**，纯文本模式在无 Pillow 的
    # 解释器上也能真跑完。
    # 只有页高特别离谱（几万像素）时才需要显式给一个 slice_h 打开它。
    slice_h: int = 0
    slice_overlap: int = 150
    seam_tol: int = 3
    limit_side_len: int = 999999  # 关键：不缩边，否则 4727px 的页会被压到 960，字全没

    def slices_enabled(self) -> bool:
        """要不要切片。0（或负数）= 不切。"""
        return int(self.slice_h) > 0

    def ocr_options(self) -> OcrOptions:
        """转成 group_lines / clean_lines 直接吃的参数对象。"""
        return OcrOptions(
            text_score=float(self.min_score),
            min_chars=int(self.min_chars),
            drop_watermark=bool(self.drop_watermark),
            extra_watermarks=self.extra_watermarks or "",
            gap_ratio=float(self.gap_ratio),
            x_overlap=float(self.x_overlap),
            seam_tol=int(self.seam_tol),
        )

    def request_options(self, language: str = "") -> dict:
        """组装传给 `/api/ocr` 的 options。

        顺序有讲究：先铺我们的固定项，再叠用户的 `--umi-options`，最后把
        `data.format` / `tbpu.parser` **再钉一遍**。这两个键一旦被别人改掉
        （`text` 没坐标、`multi_para` 会把行序和 `end` 改掉），成块会静默变空
        或错乱 —— 属于「不报错但结果全错」的那类，不能让它们被覆盖。

        `language` 是**解析过**的模型路径（把「English」翻成
        `models/config_en.txt` 是 UmiEngine 的活，那要问服务端有哪些可选值）。
        传空就用 `self.language` 原值。
        """
        out: Dict[str, object] = {"ocr.limit_side_len": int(self.limit_side_len),
                                  "ocr.maxSideLen": int(self.limit_side_len)}
        if self.options_json.strip():
            try:
                extra = json.loads(self.options_json)
            except json.JSONDecodeError as e:
                raise UmiError(f"--umi-options 不是合法 JSON：{e}") from e
            if not isinstance(extra, dict):
                raise UmiError("--umi-options 必须是一个 JSON 对象（{...}）")
            out.update(extra)
        lang = (language or self.language).strip()
        if lang:
            out["ocr.language"] = lang
        out["data.format"] = "dict"
        out["tbpu.parser"] = "none"
        return out


class UmiEngine:
    """一页一次 POST。**内部串行**（Umi 的官方文档明说并发支持差）。"""

    def __init__(self, opt: Optional[UmiOptions] = None, log=None,
                 http=None) -> None:
        self.opt = opt or UmiOptions()
        self.log = log or (lambda m: None)
        self.http = http or HttpTransport(self.opt)
        self.calls = 0
        self.seconds = 0.0
        self.slices = 0
        # 翻译层的 --workers 会开多线程，而 Umi 后端扛不住并发：官方文档
        # 「尽量不要并发调用」，并发会把它打成 ECONNREFUSED。所以在这里串起来。
        self._lock = threading.Lock()
        self._lang_cache: Dict[str, str] = {}

    # -- 地址 -------------------------------------------------------------
    def endpoints(self) -> Tuple[str, str]:
        return _endpoints(self.opt.url)

    # -- 语言名 → 模型路径 -------------------------------------------------
    def language_options(self) -> List[Tuple[str, str]]:
        """服务端认的 (模型路径, 人话名字) 列表。取不到就返回空表。"""
        try:
            opts = self.get_options()
        except UmiError:
            return []
        item = opts.get("ocr.language")
        if not isinstance(item, dict):
            return []
        out: List[Tuple[str, str]] = []
        for c in item.get("optionsList") or []:
            if isinstance(c, (list, tuple)) and len(c) >= 2:
                out.append((str(c[0]), str(c[1])))
        return out

    def resolve_language(self, value: str = "") -> str:
        """把用户写的语言翻成 `ocr.language` 认的模型路径。

        **为什么需要这一层**：`ocr.language` 的真实取值是模型文件路径
        （`models/config_en.txt`），人却会说「English」「韩语」「ko」。直接把手写的
        字符串透传过去，Umi 会回一个参数错误 —— 而这发生在整章跑起来之后，
        报错信息还完全看不出该怎么填。

        认的写法（都不区分大小写）：
          · 完整路径     models/config_en.txt
          · 文件名       config_en.txt
          · 短名         en / chinese / japan
          · 界面上的名字  English / 한국어 / 日本語 / 简体中文
          · 常用别名     zh / ch / ja / jp / ko / kr / ru / cht / 英文 / 韩语 …
        解析不出来就抛错，并把**服务端真实可选值**列出来 —— 比让 Umi 报参数错强。
        """
        raw = (value or self.opt.language).strip()
        if not raw:
            return ""
        # 缓存**必须按输入值分键**。踩过：一开始缓存是一个裸字段，于是第一次
        # 解析出 `models/config_en.txt` 之后，问它「韩语」也照样回英文模型 ——
        # 换语种完全失效，而日志上看不出任何异常（探活打印的还是对的）。
        cached = self._lang_cache.get(raw)
        if cached is not None:
            return cached
        cands = self.language_options()
        if not cands:
            # 拿不到可选值（老版本 / 服务刚起）就别自作主张，原样透传。
            self._lang_cache[raw] = raw
            return raw

        low = raw.lower().replace("\\", "/")
        by_stem: Dict[str, str] = {}
        for path, label in cands:
            stem = path.rsplit("/", 1)[-1]                      # config_en.txt
            bare = stem[:-4] if stem.endswith(".txt") else stem  # config_en
            short = bare[len("config_"):] if bare.startswith("config_") else bare
            for key in (path.lower().replace("\\", "/"), stem.lower(), bare.lower(),
                        short.lower(), label.lower()):
                by_stem.setdefault(key, path)
            self._lang_alias(by_stem, short.lower(), path)

        hit = by_stem.get(low) or by_stem.get(low.rsplit("/", 1)[-1])
        if hit:
            self._lang_cache[raw] = hit
            return hit

        # 我们的别名表（服务端只会给人话名字，不会给 zh/ko 这种写法）
        key = _LANG_HINTS.get(low)
        if key:
            for path, _label in cands:
                if path.rsplit("/", 1)[-1].lower() == f"config_{key}.txt":
                    self._lang_cache[raw] = path
                    return path

        names = "、".join(f"{label}（{path}）" for path, label in cands)
        raise UmiError(
            f"不认识的语言/模型：{raw}\n"
            f"Umi-OCR 现在可选：{names}\n"
            "（也可以只写 en / ko / ja / ch 这种短名，或直接给 models/config_xx.txt 全路径）")

    @staticmethod
    def _lang_alias(by_stem: Dict[str, str], short: str, path: str) -> None:
        for alias in _LANG_ALIASES.get(short, ()):
            by_stem.setdefault(alias, path)

    # -- 探活 -------------------------------------------------------------
    def get_options(self) -> dict:
        """查询参数定义（顺带验活）。服务没起来时给人话。"""
        _, opt_url = self.endpoints()
        try:
            data = self.http.get_options(opt_url)
        except UmiError:
            raise
        except Exception as e:  # noqa: BLE001
            raise UmiError(NO_SERVER_MSG.format(url=self.opt.url)
                           + f"\n（底层错误：{type(e).__name__}: {e}）") from e
        if not isinstance(data, dict) or not data:
            raise UmiError(NO_SERVER_MSG.format(url=self.opt.url))
        return data

    def check_health(self) -> None:
        """建引擎时先调它：服务没起来就立刻给人话，别等第一页白跑一遍。"""
        self.get_options()

    # -- 一页 -------------------------------------------------------------
    def _payload_for(self, blob: bytes, y_offset: int) -> dict:
        # 语言在这里才解析：要把「English」翻成模型路径，得先问服务端有哪些可选值。
        return {"base64": base64.b64encode(blob).decode("ascii"),
                "options": self.opt.request_options(self.resolve_language())}

    def _ocr_bytes(self, blob: bytes, y_offset: int) -> List[LineBox]:
        ocr_url, _ = self.endpoints()
        lines = lines_from_payload(self.http.post_ocr(
            ocr_url, self._payload_for(blob, y_offset)))
        self.calls += 1
        # 切片送进去的，坐标是**切片内**的，要搬回整页
        return offset_lines(lines, y_offset)

    def _crop_png(self, path: Path, y0: int, y1: int) -> bytes:
        """裁一段并编码成 PNG。只有真要切片时才会走到这里。"""
        try:
            from PIL import Image  # noqa: F401
        except ImportError as e:
            raise UmiError(
                "这一页太长，需要切片才能识别，但没装 Pillow（切片要它来裁图）：\n"
                "  .venv/Scripts/python.exe -m pip install pillow\n"
                "或者用 --umi-slice-h 给一个大于页高的值，整页送（长条漫会掉字）"
            ) from e
        import io

        from PIL import Image
        with Image.open(path) as im:
            im.load()
            crop = im.crop((0, y0, im.size[0], y1))
            buf = io.BytesIO()
            crop.save(buf, format="PNG")
        return buf.getvalue()

    def slices_for(self, h: int) -> List[Tuple[int, int]]:
        """这一页要不要切、切成哪几段。空表 = 不切（默认就走这条）。

        判定只在一处，`read_lines` 和 `read_blocks` 都调它 —— 两处各写一遍
        迟早会漂移，而漂移的后果是「切片数报错但结果是对的」，最难查。
        """
        if not self.opt.slices_enabled() or h <= 0 or h <= int(self.opt.slice_h):
            return []
        return plan_slices(h, self.opt.slice_h, self.opt.slice_overlap)

    def read_lines(self, path: Path) -> Tuple[int, int, List[LineBox]]:
        """一页 → (宽, 高, 行框)。**默认整页送、不切片**（见 UmiOptions.slice_h）。"""
        t0 = time.time()
        raw = path.read_bytes()
        size = image_size(raw)
        w, h = size if size else (0, 0)

        with self._lock:              # 见 __init__：Umi 后端扛不住并发
            segs = self.slices_for(h)
            if not segs:
                # 不切片 —— 整页直接送，这一步**完全不碰 Pillow**
                lines = self._ocr_bytes(raw, 0)
            else:
                lines = []
                for seg in segs:
                    blob = self._crop_png(path, seg[0], seg[1])
                    for ln in self._ocr_bytes(blob, seg[0]):
                        # 被切片边界切断的框必须丢：重叠区里的相邻切片会完整
                        # 看到它，留下半截会让同一行出现两条译文。
                        if _is_clipped(seg, h, ln.box, self.opt.seam_tol):
                            continue
                        lines.append(ln)
                self.slices += len(segs)

        self.seconds += time.time() - t0
        return w, h, clamp_to_page(lines, w, h)

    def read_blocks(self, path: Path, keep_sfx: bool = True
                    ) -> Tuple[str, List[OcrBlock], int]:
        """读一页并落成块。接口与其它识别引擎一致：(语种, 块, 切片数)。"""
        t0 = time.time()
        w, h, lines = self.read_lines(path)
        # 行级框**必须聚合**：一个气泡 6 行就是 6 个框，直接喂给渲染层会变成
        # 6 块碎片译文互相打架。聚合/去重/水印/join 全走本地引擎那一套。
        # 置信度下限在这里先过一遍：Umi 自己的阈值我们拿不到，不自己过就静默失效。
        opt = self.opt
        kept = [ln for ln in lines if ln.score >= float(opt.min_score)]
        blocks = group_lines(kept, opt.ocr_options())
        if not keep_sfx:
            blocks = [b for b in blocks if b.kind != "sfx"]
        lang = page_lang(lines)
        n_slices = len(self.slices_for(h)) or 1
        cost = time.time() - t0
        self.log(f"  · {path.name}：{len(lines)} 行 → {len(blocks)} 块（{cost:.1f}s）")
        if not blocks:
            self.log(f"    ⚠ {path.name} 一个文字块都没给出（{len(lines)} 行都被过滤/没检出）。")
        return lang, blocks, n_slices

    def probe(self) -> str:
        """探活：拿到参数定义算通；再真跑一次识别（不依赖 Pillow）。

        「参数定义拿得到」只证明进程活着、端口对；**真跑一次**才能验到
        「提交 → 返回 → 解析」整条链路，包括 code 100/101 的分支。所以这里
        手搓一张纯色 PNG 送进去（纯色图返回 0 行是正常的）。
        """
        opts = self.get_options()
        keys = sorted(k for k in opts.keys() if isinstance(k, str))
        detail = f"{len(keys)} 个可调参数"
        cands = self.language_options()
        if cands:
            detail += "；语言可选：" + "、".join(
                f"{label}={path}" for path, label in cands)
        if self.opt.language.strip():
            resolved = self.resolve_language()
            detail += f"；--umi-lang 已解析为 {resolved}"

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "probe.png"
            p.write_bytes(_tiny_png())
            w, h, lines = self.read_lines(p)
        detail += (f"；真跑一页 {w}×{h}（纯白图，0 行属正常）返回 {len(lines)} 行、"
                   f"切片 {self.slices} 段")
        return f"Umi-OCR 可用（{self.opt.url}：{detail}）"


# --------------------------------------------------------------------------
# 离线自检
# --------------------------------------------------------------------------

def _selftest() -> int:
    """只测纯逻辑：解析、成块、参数、切片、串行。不联网、不启动 Umi-OCR。

    挑的都是「算错了会静默给出错误结论」的地方：
    · 把四角坐标当 x0y0x1y1 读 → 框全歪，译文嵌到别处；
    · 把 101（无文本）当失败 → 整章报错；把失败当 101 → 整页悄悄不翻；
    · `data.format` 被改成 text → 一个块都成不出来，而且不报错；
    · 行框不聚合 → 一个气泡变 6 块碎片译文。
    """
    checks: List[Tuple[str, bool, object]] = []

    def ok(name: str, cond: bool, detail=None) -> None:
        checks.append((name, bool(cond), detail))

    # ---- 四角坐标 → bbox（最要紧的一条：读错就是坐标全歪）----
    quad = [[10, 20], [110, 22], [108, 90], [8, 88]]
    ok("解析：四角坐标取外接矩形", quad_to_box(quad) == (8, 20, 110, 90),
       quad_to_box(quad))
    # 直接按下标当 x0y0x1y1 会得到 (10,20,108,90) —— 与正确值不同，说明我们没这么干
    ok("解析：不是按 x0y0x1y1 下标读的（右上角的 y 不会被当成右下角的 x）",
       quad_to_box(quad) != (10, 20, 108, 90), quad_to_box(quad))
    ok("解析：点数不足的框丢掉", quad_to_box([[0, 0], [10, 10]]) is None)
    ok("解析：坐标含非数字的框丢掉",
       quad_to_box([[0, 0], ["x", 1], [2, 2], [0, 2]]) is None)
    ok("解析：退化框丢掉",
       quad_to_box([[5, 5], [5, 5], [5, 5], [5, 5]]) is None)

    # ---- code 100 / 101 / 失败 ----
    good = {"code": 100, "data": [
        {"text": "HELLO THERE", "score": 0.98,
         "box": [[59, 66], [636, 68], [635, 196], [58, 194]], "end": "\n"},
        {"text": "", "score": 0.5,
         "box": [[0, 0], [9, 0], [9, 9], [0, 9]]},          # 空文本要丢
    ], "time": 0.3}
    lines = lines_from_payload(good)
    ok("解析：成功时读出行", len(lines) == 1 and lines[0].text == "HELLO THERE",
       [l.text for l in lines])
    ok("解析：坐标已转成 bbox", lines and lines[0].box == (58, 66, 636, 196),
       lines[0].box if lines else None)
    ok("解析：置信度带上", lines and abs(lines[0].score - 0.98) < 1e-9,
       lines[0].score if lines else None)

    ok("code=101 是「无文本」→ 空列表而不是抛错（关键：当失败会整章报错）",
       lines_from_payload({"code": 101, "data": "图中无文本"}) == [])
    ok("code=902 是失败 → 抛错并带上服务端原因（关键：静默吞掉会整页不翻）",
       _raises(lambda: lines_from_payload(
           {"code": 902, "data": "向识别器进程传入指令失败"}), "识别器进程"))
    ok("code=100 但 data 是纯文本 → 抛错（说明 data.format 没生效）",
       _raises(lambda: lines_from_payload({"code": 100, "data": "HELLO"}),
               "data.format"))
    ok("返回体不是字典 → 抛错",
       _raises(lambda: lines_from_payload("oops")))
    ok("没有 code 字段 → 抛错",
       _raises(lambda: lines_from_payload({"data": []})))

    # ---- 真换行容错（文档里明说的坑）----
    nl = ('{"code": 100, "data": [{"text": "LINE ONE\nLINE TWO", "score": 0.9, '
          '"box": [[0, 0], [10, 0], [10, 10], [0, 10]]}]}')
    parsed = _loads(nl.encode("utf-8"))
    ok("容错：返回体里有真换行也能解析（长度按转义换行还原）",
       isinstance(parsed, dict) and parsed.get("code") == 100
       and "\n" in parsed["data"][0]["text"],
       parsed.get("data") if isinstance(parsed, dict) else parsed)
    ok("容错：正常的单行 JSON 原样解析",
       _loads(b'{"code": 100, "data": []}')["code"] == 100)
    esc = b'{"code": 100, "data": [{"text": "\\u4f60\\u597d", "score": 1, "box": [[0,0],[9,0],[9,9],[0,9]]}]}'
    ok("容错：\\uXXXX 转义能还原成中文",
       _loads(esc)["data"][0]["text"] == "你好", _loads(esc)["data"][0]["text"])
    ok("容错：彻底不是 JSON 时给人话错误",
       _raises(lambda: _loads(b"<html>nope</html>"), "不是合法 JSON"))

    # ---- 参数组装：两个键必须被钉死 ----
    o = UmiOptions()
    ro = o.request_options()
    ok("参数：默认带 data.format=dict（关键：text 模式没坐标，静默成 0 块）",
       ro.get("data.format") == "dict", ro.get("data.format"))
    ok("参数：默认带 tbpu.parser=none（自己聚合，不让它先排版）",
       ro.get("tbpu.parser") == "none", ro.get("tbpu.parser"))
    ok("参数：不传 -umi-options 时不带 language",
       "ocr.language" not in ro, ro)
    ok("参数：--umi-lang 会透传成 ocr.language",
       UmiOptions(language="models/config_korean.txt").request_options()
       .get("ocr.language") == "models/config_korean.txt")
    user = UmiOptions(options_json='{"ocr.cls": true, "data.format": "text"}')
    ro2 = user.request_options()
    ok("参数：用户自定义项被合并（ocr.cls 生效）", ro2.get("ocr.cls") is True, ro2)
    ok("参数：用户想改 data.format=text 会被钉回 dict（关键：不钉就静默 0 块）",
       ro2.get("data.format") == "dict", ro2.get("data.format"))
    ok("参数：用户改不掉 tbpu.parser",
       UmiOptions(options_json='{"tbpu.parser": "multi_para"}')
       .request_options().get("tbpu.parser") == "none")
    ok("参数：--umi-options 不是 JSON 时给人话",
       _raises(lambda: UmiOptions(options_json="{oops}").request_options(),
               "不是合法 JSON"))
    ok("参数：--umi-options 不是对象时给人话",
       _raises(lambda: UmiOptions(options_json="[1,2]").request_options(),
               "JSON 对象"))

    # ---- 语言名 → 模型路径 ----
    # 真实取值是模型文件路径（models/config_en.txt），让人手写这个太别扭；但也不能
    # 自己拍一套名字 —— 可选值必须以服务端 get_options 为准（版本不同带的库不同）。
    # 所以这一层是「人话 → 路径」的翻译，翻不出来就报错并列出真实可选值。
    # ⚠ 替身要开 with_options=True：默认那个是「服务连不上」的场景，拿不到可选值。
    def lang_of(v: str) -> str:
        e = UmiEngine(UmiOptions(language=v), log=lambda m: None,
                      http=_FakeUmi(with_options=True))
        return e.resolve_language()

    ok("语言：人话名字 English → 模型路径",
       lang_of("English") == "models/config_en.txt", lang_of("English"))
    ok("语言：常用短名 ko → 韩文模型",
       lang_of("ko") == "models/config_korean.txt", lang_of("ko"))
    ok("语言：界面上的原文（한국어）也认",
       lang_of("한국어") == "models/config_korean.txt", lang_of("한국어"))
    ok("语言：zh 归到中文模型（路径短名是 chinese，靠别名表兜住）",
       lang_of("zh") == "models/config_chinese.txt", lang_of("zh"))
    ok("语言：直接给全路径原样通过",
       lang_of("models/config_en.txt") == "models/config_en.txt")
    ok("语言：只给文件名也认", lang_of("config_en.txt") == "models/config_en.txt",
       lang_of("config_en.txt"))
    ok("语言：大小写不敏感", lang_of("ENGLISH") == "models/config_en.txt",
       lang_of("ENGLISH"))
    ok("语言：不传语言时不动 ocr.language（让它用自己的默认）",
       "ocr.language" not in UmiOptions(language="").request_options())
    ok("语言：解析结果会被写进请求参数",
       UmiEngine(UmiOptions(language="English"), log=lambda m: None,
                 http=_FakeUmi(with_options=True))
       .opt.request_options("models/config_en.txt").get("ocr.language")
       == "models/config_en.txt")
    # 认不出来必须报错，而且要把真实可选值列出来 —— 比让 Umi 回一个参数错误强得多，
    # 那种错误发生在整章跑起来之后，信息还完全看不出该怎么填。
    ok("语言：认不出来要报错并列出真实可选值",
       _raises(lambda: lang_of("klingon"), "不认识的语言", "简体中文",
               "models/config_en.txt"))
    # ⚠ 上面每条都新建了引擎，所以「缓存按输入分键」这件事一条都测不到。
    # 踩过：缓存曾经是一个裸字段，于是**第一次解析出的模型会被后续所有输入复用**
    # —— 换语种彻底失效（问「韩语」也回英文模型），而日志上看不出任何异常。
    # 这条用一个引擎连问几种语言，专门顶住它。
    # （替身只提供 chinese / en / korean 三种，别拿它没带的语种测。）
    e_multi = UmiEngine(UmiOptions(language="English"), log=lambda m: None,
                        http=_FakeUmi(with_options=True))
    got_multi = [e_multi.resolve_language(v)
                 for v in ("English", "ko", "한국어", "简体中文", "ko")]
    ok("语言：同一个引擎连问不同语言要分别解析（缓存不能串）",
       got_multi == ["models/config_en.txt", "models/config_korean.txt",
                     "models/config_korean.txt", "models/config_chinese.txt",
                     "models/config_korean.txt"],
       got_multi)

    # ---- 切片：**默认不切**（实测结论，见模块说明里的 5 页对照）----
    ok("切片：默认不切（slice_h=0）", not UmiOptions().slices_enabled())
    ok("切片：显式给正数才切", UmiOptions(slice_h=1200).slices_enabled())
    ok("切片：给 0 / 负数都当不切",
       not UmiOptions(slice_h=0).slices_enabled()
       and not UmiOptions(slice_h=-5).slices_enabled())

    def nseg(h: int, opt_: UmiOptions) -> int:
        return len(UmiEngine(opt_, log=lambda m: None,
                             http=_FakeUmi()).slices_for(h))

    ok("切片：默认下 4727px 的整页也不切（请求数少 4 倍）",
       nseg(4727, UmiOptions()) == 0, nseg(4727, UmiOptions()))
    ok("切片：显式 1200 时同一页会被切开", nseg(4727, UmiOptions(slice_h=1200)) >= 3,
       nseg(4727, UmiOptions(slice_h=1200)))
    ok("切片：页高小于切片高时还是整页送",
       nseg(900, UmiOptions(slice_h=1200)) == 0)
    ok("切片：尺寸读不出来（h=0）也不切，别对着空图瞎打接口",
       nseg(0, UmiOptions(slice_h=1200)) == 0)

    # ---- 探活用的自制图 ----
    # `--probe-umi` 要真跑一次识别才敢说链路通，而造图不该反过来要求 Pillow
    # （默认不切片时整条识别路径本来就不需要它）。所以这张图必须自己能被读出来。
    ok("探活图：手搓 PNG 能被自己的尺寸嗅探读出来",
       image_size(_tiny_png(240, 90)) == (240, 90), image_size(_tiny_png(240, 90)))
    ok("探活图：是合法 PNG 头", _tiny_png(4, 4).startswith(b"\x89PNG\r\n\x1a\n"))

    # ---- 地址规范化 ----
    ok("地址：根地址拼成 /api/ocr",
       _endpoints("http://127.0.0.1:1224")[0] == "http://127.0.0.1:1224/api/ocr",
       _endpoints("http://127.0.0.1:1224"))
    ok("地址：结尾斜杠不产生双斜杠",
       _endpoints("http://127.0.0.1:1224/")[0]
       == "http://127.0.0.1:1224/api/ocr")
    ok("地址：直接给全路径时不再拼一遍",
       _endpoints("http://127.0.0.1:1224/api/ocr")[0]
       == "http://127.0.0.1:1224/api/ocr")
    ok("地址：参数查询接口跟着走",
       _endpoints("http://127.0.0.1:1224/api/ocr")[1]
       == "http://127.0.0.1:1224/api/ocr/get_options")
    ok("地址：换端口也认（全局设置里可以改）",
       _endpoints("http://127.0.0.1:1234")[0] == "http://127.0.0.1:1234/api/ocr")

    # ---- 尺寸嗅探（不装 Pillow 也要能读）----
    ok("尺寸：PNG",
       image_size(_png(320, 480)) == (320, 480), image_size(_png(320, 480)))
    ok("尺寸：GIF", image_size(_gif(64, 90)) == (64, 90), image_size(_gif(64, 90)))
    ok("尺寸：BMP", image_size(_bmp(128, 256)) == (128, 256),
       image_size(_bmp(128, 256)))
    ok("尺寸：JPEG", image_size(_jpeg(200, 300)) == (200, 300),
       image_size(_jpeg(200, 300)))
    ok("尺寸：乱码不会被当成图片", image_size(b"\x00" * 100) is None)
    ok("尺寸：太短直接返回 None", image_size(b"PNG") is None)

    # ---- 成块：**必须聚合** ----
    bubble = [
        LineBox(box=(100, 100, 300, 130), text="NOW THAT WE", score=0.9),
        LineBox(box=(100, 132, 300, 162), text="ARE ALL WARMED", score=0.9),
        LineBox(box=(100, 164, 300, 194), text="UP AND READY", score=0.9),
    ]
    blks = lines_to_blocks(bubble, UmiOptions())
    ok("成块：同气泡三行聚成一个块（关键：行级必须聚合）",
       len(blks) == 1, [b.text for b in blks])
    ok("成块：拼句时补空格",
       blks and blks[0].text == "NOW THAT WE ARE ALL WARMED UP AND READY",
       blks[0].text if blks else None)
    ok("成块：多行判为气泡", blks and blks[0].kind == "bubble",
       blks[0].kind if blks else None)

    far = [
        LineBox(box=(100, 100, 300, 130), text="FIRST BUBBLE", score=0.9),
        LineBox(box=(100, 700, 300, 730), text="SECOND BUBBLE", score=0.9),
    ]
    ok("成块：相距很远的两块不被合并",
       len(lines_to_blocks(far, UmiOptions())) == 2,
       len(lines_to_blocks(far, UmiOptions())))

    wm = [
        LineBox(box=(10, 10, 200, 40), text="MANGA18.CLUB", score=0.9),
        LineBox(box=(10, 100, 300, 130), text="REAL LINE", score=0.9),
    ]
    ok("成块：水印不进块（关键：误判会删真台词，这里是该删的水印）",
       [b.text for b in lines_to_blocks(wm, UmiOptions())] == ["REAL LINE"],
       [b.text for b in lines_to_blocks(wm, UmiOptions())])
    ok("成块：关掉水印过滤时收进来",
       len(lines_to_blocks(wm, UmiOptions(drop_watermark=False))) == 2)

    sfx = [LineBox(box=(10, 100, 200, 200), text="BANG", score=0.9)]
    ok("成块：keep_sfx=False 时拟声词被过滤",
       lines_to_blocks(sfx, UmiOptions(), keep_sfx=False) == [])
    ok("成块：默认保留拟声词",
       len(lines_to_blocks(sfx, UmiOptions())) == 1)

    low = [LineBox(box=(10, 100, 300, 130), text="GARBAGE TEXT", score=0.2)]
    ok("成块：置信度低于下限的丢掉（Umi 自己的阈值我们拿不到，得自己过）",
       lines_to_blocks(low, UmiOptions(min_score=0.5)) == [])
    short = [LineBox(box=(10, 100, 300, 130), text="A", score=0.9)]
    ok("成块：太短的丢掉", lines_to_blocks(short, UmiOptions()) == [])

    # ---- 夹紧 ----
    oob = clamp_to_page([LineBox(box=(-50, -50, 900, 99999), text="HI")], 600, 400)
    ok("夹紧：越界框被夹回画面内",
       oob and oob[0].box == (0, 0, 600, 400), oob[0].box if oob else None)
    ok("夹紧：尺寸未知（0×0）时原样返回，不把框夹没",
       len(clamp_to_page([LineBox(box=(-5, -5, 50, 50), text="HI")], 0, 0)) == 1)

    # ---- 语种 ----
    ok("语种：整页英文判成 en",
       page_lang([LineBox(box=(0, 0, 10, 10), text="HELLO THERE MY FRIEND")]) == "en")
    ok("语种：短到判不出就留空（交给上层兜底）",
       page_lang([LineBox(box=(0, 0, 10, 10), text="AH")]) == "",
       page_lang([LineBox(box=(0, 0, 10, 10), text="AH")]))
    ok("语种：韩文判成 ko",
       page_lang([LineBox(box=(0, 0, 10, 10), text="안녕하세요 반갑습니다")]) == "ko")

    # ---- 端到端（假传输 + 真文件）----
    # 用临时目录写一张真 PNG：`read_lines` 要从文件头读尺寸，喂不存在的路径
    # 会变成在测 FileNotFoundError。页高用真页高度（4727），而且**用出厂默认参数**
    # （slice_h=0 = 不切）—— 走的就是「整页送」那条路，**完全不碰 Pillow**，
    # 无 Pillow 的解释器上也能跑完这一整段，测的也正是实际会跑的那条路。
    with tempfile.TemporaryDirectory() as td:
        small = Path(td) / "001.png"
        small.write_bytes(_png(720, 4727))
        noslice = UmiOptions()

        fake = _FakeUmi()
        eng = UmiEngine(noslice, log=lambda m: None, http=fake)
        lang, b, n = eng.read_blocks(small)
        ok("端到端：假接口跑通全链路", lang == "en" and len(b) == 1 and n == 1,
           f"lang={lang} n={len(b)} blocks={[x.text[:14] for x in b]}")
        ok("端到端：水印在成块前被挡掉",
           all("MANGA18" not in x.text for x in b), [x.text for x in b])
        ok("端到端：请求体带 data.format=dict 与 tbpu.parser=none",
           fake.last_options.get("data.format") == "dict"
           and fake.last_options.get("tbpu.parser") == "none", fake.last_options)
        ok("端到端：base64 不带 data: 前缀（带上会被服务端拒）",
           bool(fake.last_b64) and not fake.last_b64.startswith("data:"),
           (fake.last_b64 or "")[:24])
        ok("端到端：走的是 /api/ocr", fake.last_url.endswith("/api/ocr"),
           fake.last_url)
        ok("端到端：默认不切片（slices 计数 0，整条路不碰 Pillow）",
           eng.slices == 0, eng.slices)

        # 语言从「人话」到「真正发出去的模型路径」要一路走通 —— 中间任何一环
        # （解析、缓存、写进 payload）漏掉，都是静默用错模型。
        fake_l = _FakeUmi(with_options=True)
        eng_l = UmiEngine(UmiOptions(language="English"),
                          log=lambda m: None, http=fake_l)
        eng_l.read_blocks(small)
        ok("端到端：--umi-lang English 真正发出的是模型路径",
           fake_l.last_options.get("ocr.language") == "models/config_en.txt",
           fake_l.last_options.get("ocr.language"))

        # 101 无文本的页：不该抛错，应该返回 0 块
        e101 = UmiEngine(noslice, log=lambda m: None, http=_FakeUmi(code=101))
        try:
            lang0, b0, _ = e101.read_blocks(small)
            ok("端到端：整页无文本（101）返回 0 块而不抛错",
               lang0 == "" and b0 == [], (lang0, b0))
        except Exception as e:  # noqa: BLE001
            ok("端到端：整页无文本（101）返回 0 块而不抛错", False, e)

        # 失败：必须抛错，不能静默变 0 块
        e_fail = UmiEngine(noslice, log=lambda m: None,
                           http=_FakeUmi(code=902, msg="识别器进程崩了"))
        ok("端到端：识别失败要抛错而不是静默返回 0 块",
           _raises(lambda: e_fail.read_blocks(small), "识别器进程崩了"))

        # ---- 串行：并发调用也不能同时打到 Umi ----
        conc = _FakeUmi(track_concurrency=True)
        eng2 = UmiEngine(noslice, log=lambda m: None, http=conc)
        threads = [threading.Thread(target=eng2.read_lines, args=(small,))
                   for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        ok("并发：6 个线程同时调用，实际打到 Umi 的并发峰值是 1"
           "（官方文档说并发差）", conc.peak == 1, conc.peak)

    # ---- 服务没起来：给人话 ----
    dead = UmiEngine(UmiOptions(url="http://127.0.0.1:1", retries=1, timeout=0.5),
                     log=lambda m: None)
    ok("探活：服务没起来时给人话（含「启动 Umi-OCR」「HTTP 服务」）",
       _raises(lambda: dead.get_options(), "启动 Umi-OCR", "HTTP 服务", "1224"))
    ok("探活：错误里带上用户给的地址",
       _raises(lambda: dead.get_options(), "127.0.0.1:1"))

    # ---- 探活成功 ----
    live = UmiEngine(UmiOptions(), log=lambda m: None,
                     http=_FakeUmi(with_options=True))
    ok("探活：能拿到参数定义并报出语言可选值",
       "Umi-OCR 可用" in live.probe() and "语言可选" in live.probe(),
       live.probe())

    # ---- 切片 ----
    plan = plan_slices(4727, 1200, 150)
    ok("切片：长条按 plan_slices 切开（和本地 ocr 引擎同一套判据）",
       len(plan) > 1 and plan[0][0] == 0 and plan[-1][1] == 4727, plan[:3])
    ok("切片：切片高度设得比页高大时不切",
       plan_slices(4727, 999999, 150) == [(0, 4727)])
    # 切片内的坐标搬回整页 —— 算错的表现是译文整体错位一个切片高，识别结果却正常
    off = offset_lines([LineBox(box=(10, 20, 100, 60), text="HI", score=0.9)], 1200)
    ok("切片：切片内坐标搬回整页（关键：算错会整体错位一个切片高）",
       off[0].box == (10, 1220, 100, 1260), off[0].box)
    ok("切片：偏移为 0 时原样返回（整页送的那条路）",
       offset_lines([LineBox(box=(10, 20, 100, 60), text="HI")], 0)[0].box
       == (10, 20, 100, 60))
    # 坐标搬回后，越界夹紧要按**整页**尺寸算
    ok("切片：搬回整页后仍按整页尺寸夹紧",
       clamp_to_page(off, 720, 4727)[0].box == (10, 1220, 100, 1260),
       clamp_to_page(off, 720, 4727)[0].box)

    bad = [c for c in checks if not c[1]]
    for name, cond, detail in checks:
        mark = "√" if cond else "×"
        extra = ""
        if not cond and detail is not None:
            extra = f"\n        实际：{detail}"
        print(f"  {mark} {name}{extra}")
    print(f"\n  {len(checks) - len(bad)}/{len(checks)} 项通过")
    return 0 if not bad else 1


# --------------------------------------------------------------------------
# 自检用的小工具（都是纯内存构造，不写盘、不联网）
# --------------------------------------------------------------------------

def lines_to_blocks(lines: Sequence[LineBox], opt: Optional[UmiOptions] = None,
                    keep_sfx: bool = True) -> List[OcrBlock]:
    """行框 → 块。给自检和上层用（引擎内部也走这条，保证口径一致）。"""
    opt = opt or UmiOptions()
    kept = [ln for ln in lines if ln.score >= float(opt.min_score)]
    blocks = group_lines(kept, opt.ocr_options())
    if not keep_sfx:
        blocks = [b for b in blocks if b.kind != "sfx"]
    return blocks


def _raises(fn, *needles) -> bool:
    """fn() 必须抛 UmiError，且消息里包含全部 needles（用来确认「给了人话」）。"""
    try:
        fn()
    except UmiError as e:
        return all(n in str(e) for n in needles) if needles else True
    except Exception:  # noqa: BLE001
        return False
    return False


def _png(w: int, h: int) -> bytes:
    # 直接复用探活用的那个手搓 PNG（_tiny_png），别再写第二个 PNG 生成器
    # —— 两份实现迟早分叉，而分叉之后「夹具坏了」和「产品代码坏了」就分不清了。
    return _tiny_png(w, h)


def _gif(w: int, h: int) -> bytes:
    """最小但**结构完整**的 GIF：头 + 逻辑屏幕描述符 + 2 色全局色表 + 结束符。

    注意别只写 6+4 字节的头：`image_size` 有个最短长度护栏（挡纯乱码），
    比它短的输入会被直接判成"不是图片"，那样测的就不是读取逻辑了。
    """
    lsd = struct.pack("<HHBBB", w, h, 0xF0, 0, 0)   # 含 2 色 GCT 标志
    gct = b"\x00\x00\x00\xff\xff\xff"
    return b"GIF89a" + lsd + gct + b"\x3b"


def _bmp(w: int, h: int) -> bytes:
    """BITMAPFILEHEADER(14) + BITMAPINFOHEADER(40)。

    `biHeight` 是 **4 字节**（不是 2 字节）—— 这一点我第一版写错过，测试当场
    报出 (128, 65792)：字段一错位，后面所有值都跟着挪。
    """
    header = b"BM" + struct.pack("<IHHI", 54, 0, 0, 54)
    info = struct.pack("<iiiHHIIIIII", 40, w, h, 1, 24, 0, 0, 0, 0, 0, 0)
    return header + info


def _jpeg(w: int, h: int) -> bytes:
    """最小可解析的 JPEG 头：SOI + SOF0 + EOI（不需要真能解码）。"""
    sof = (b"\xff\xc0" + struct.pack(">H", 17) + b"\x08"
           + struct.pack(">HH", h, w) + b"\x03" + b"\x01\x11\x00"
           + b"\x02\x11\x00" + b"\x03\x11\x00")
    return b"\xff\xd8" + sof + b"\xff\xd9"


class _FakeUmi:
    """假传输：把 HTTP 两段全替掉，离线跑全链路。

    故意做成「按调用次数区分行为」，因为好几条断言要的是
    「整页无文本 / 失败 / 有内容」三种返回，而不是真的去解析图片。
    """

    OPTIONS = {
        "ocr.language": {
            "title": "语言/模型库",
            "optionsList": [["models/config_chinese.txt", "简体中文"],
                            ["models/config_en.txt", "English"],
                            ["models/config_korean.txt", "한국어"]],
            "type": "enum", "default": "models/config_chinese.txt",
        },
        "data.format": {"type": "enum", "default": "dict"},
        "tbpu.parser": {"type": "enum", "default": "multi_para"},
    }

    def __init__(self, code: int = 100, msg: str = "", payload=None,
                 with_options: bool = False, track_concurrency: bool = False):
        self.code = code
        self.msg = msg
        self.with_options = with_options
        self.track_concurrency = track_concurrency
        self.last_options: dict = {}
        self.last_b64 = ""
        self.last_url = ""
        self.calls = 0
        self.peak = 0
        self._live = 0
        self._lock = threading.Lock()
        # 一页里的行：一个 3 行气泡 + 一条水印 + 一条 4 行气泡（覆盖聚合与水印）
        self.payload = payload if payload is not None else {
            "code": 100,
            "data": [
                {"text": "MANGA18.CLUB", "score": 0.93,
                 "box": [[63, 373], [527, 373], [527, 431], [63, 431]]},
                {"text": "NOW THAT WE", "score": 0.95,
                 "box": [[187, 3812], [513, 3812], [513, 3864], [187, 3864]]},
                {"text": "ARE ALL WARMED", "score": 0.95,
                 "box": [[187, 3866], [513, 3866], [513, 3918], [187, 3918]]},
                {"text": "UP AND READY", "score": 0.95,
                 "box": [[187, 3920], [513, 3920], [513, 3972], [187, 3972]]},
            ],
        }

    # -- 替身接口（和 HttpTransport 同名）--
    def post_ocr(self, ocr_url: str, payload: dict) -> object:
        self.last_url = ocr_url
        self.last_b64 = str(payload.get("base64") or "")
        self.last_options = dict(payload.get("options") or {})
        if self.track_concurrency:
            with self._lock:
                self._live += 1
                self.peak = max(self.peak, self._live)
            try:
                time.sleep(0.05)
            finally:
                with self._lock:
                    self._live -= 1
        self.calls += 1
        if self.code == 101:
            return {"code": 101, "data": "图中无文本"}
        if self.code != 100:
            return {"code": self.code, "data": self.msg}
        return self.payload

    def get_options(self, options_url: str) -> object:
        self.last_url = options_url
        self.calls += 1
        if not self.with_options:
            raise UmiError("连接被拒绝")
        return self.OPTIONS


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("--selftest", "selftest"):
        return _selftest()
    if args[0] == "--probe":
        url = args[1] if len(args) > 1 else DEFAULT_URL
        try:
            print(UmiEngine(UmiOptions(url=url), log=lambda m: print(m)).probe())
        except UmiError as e:
            print(f"探活失败：{e}")
            return 2
        return 0
    print(__doc__)
    print("用法：\n"
          "  python manga18_umi.py --selftest        # 离线自检\n"
          "  python manga18_umi.py --probe [地址]    # 探活（默认 127.0.0.1:1224）\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
