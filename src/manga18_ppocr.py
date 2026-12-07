# -*- coding: utf-8 -*-
"""PP-OCRv6 云端识别引擎 —— 第四个引擎。

用法：
    python manga18_dl.py translate <目录> --engine ppocr --paddle-token <token>

和另外三个引擎的关系：

| | vision（视觉大模型） | ocr（本地 RapidOCR） | paddle（PaddleOCR-VL） | ppocr（本模块） |
|---|---|---|---|---|
| 认字 | 模型看图 | 本机 CPU 跑 ONNX | 百度在线 VLM | 百度在线 PP-OCRv6 |
| 位置 | 模型给框 | **行级**框（要聚合）| **区域级**框 | **行级**框（要聚合）|
| 花钱 | 要 API Key | 零 | 零（要 token）| 零（要 token）|
| 联网 | 要 | 不要 | 要 | 要 |

## 它和 `paddle` 引擎是同一个接口，但**任务类型不同**

同一个 job 接口（`/api/v2/ocr/jobs`）下有两类任务，返回结构完全不同：

· `doc_parsing` 类（PaddleOCR-VL-1.6 / PP-StructureV3）→ 返回 `layoutParsingResults`，
  是**版面区域框**。这就是 `paddle` 引擎。
· `ocr` 类（PP-OCRv6 / PP-OCRv5 / PP-OCRv5-latin）→ 返回 `ocrResults`，
  是**检测+识别的行级框**。这就是本模块。

实测（2026-09-22，600×160 探针图）确认：`model_type` 这个表单字段其实**可有可无**，
真正的分派靠 `model` 名（给 `PP-OCRv6` 就返回 `ocrResults`，给 `PaddleOCR-VL-1.6`
就返回 `layoutParsingResults`）。为了明确，本模块还是把 `model_type=ocr` 显式带上。

## 返回结构（关键，别和 paddle 混）

```json
result.ocrResults[0].prunedResult = {
  "rec_texts":  ["HELLO THERE MY FRIEND", "LET ME SHOOT ONE LOAD"],  // 行文本
  "rec_scores": [0.981, 0.961],                                     // 置信度
  "rec_boxes":  [[0,39,126,52], [0,94,127,107]],                    // 行框 x0y0x1y1
  "rec_polys":  [...], "dt_polys": [...]                            // 四边形（备用）
}
result.dataInfo = {"width": 600, "height": 160}                     // 画面尺寸
```

注意是 `ocrResults` 不是 `layoutParsingResults`，尺寸在 `dataInfo` 不是在 `prunedResult`。

## 粒度是「行级」⇒ 必须做气泡聚合

这一点和本地 `ocr` 引擎**完全一样**（不是 paddle 那种"一个气泡一个框"）：一个气泡里
6 行字就是 6 个行框，直接喂给渲染层会变成 6 块碎片译文互相打架。所以本模块**复用
`manga18_ocr.group_lines`** 做聚合 —— 阈值、去重、join 规则都跟本地引擎共用一套，
换个引擎不会让同一句话变样。

## token

和 paddle 共用（同一个 AI Studio 服务）。解析顺序：显式参数 > 环境变量 PADDLEOCR_TOKEN。
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from manga18_ocr import (LineBox, OcrBlock, OcrOptions, detect_lang, group_lines,
                         is_watermark)

JOB_URL = "https://paddleocr.aistudio-app.com/api/v2/ocr/jobs"
DEFAULT_MODEL = "PP-OCRv6"
TOKEN_ENV = "PADDLEOCR_TOKEN"

# 可选的 PP-OCR 管线模型。medium 以外都是留给排查的，别随手换。
KNOWN_MODELS = ("PP-OCRv6", "PP-OCRv5", "PP-OCRv5-latin")


class PpOcrError(RuntimeError):
    """接口层面的失败（token 无效、任务失败、超时）。消息要能直接给用户看。"""


# --------------------------------------------------------------------------
# 纯逻辑层：解析返回值 → 行框 —— 不联网、不加载模型，可离线自检
# --------------------------------------------------------------------------

@dataclass
class PpOcrOptions:
    """引擎参数。识别相关的阈值直接复用 OcrOptions 的语义，别在两处各定一套。"""
    token: str = ""
    base_url: str = JOB_URL
    model: str = DEFAULT_MODEL
    min_score: float = 0.5       # 识别置信度下限（与本地引擎同口径）
    min_chars: int = 2           # 少于此字符数的行直接丢
    drop_watermark: bool = True
    extra_watermarks: str = ""
    # 气泡聚合参数（转交 group_lines，和本地引擎共用一套几何判据）
    gap_ratio: float = 0.85
    x_overlap: float = 0.35
    timeout: float = 60.0        # 单次 HTTP 超时
    max_wait: float = 300.0      # 一个任务最多等多久
    poll: float = 2.0            # 轮询间隔
    retries: int = 3             # 单次请求的重试次数
    proxy: str = ""

    def resolved_token(self) -> str:
        return (self.token or os.environ.get(TOKEN_ENV) or "").strip()

    def ocr_options(self) -> OcrOptions:
        """转成 group_lines / clean_lines 直接吃的参数对象。

        `min_height` / `wh_ratio` 交给引擎默认值（在线检测器已经按模型自己的
        阈值筛过一遍，我们没有检测阶段的原始分数，就别再叠一层不确定的过滤）。
        """
        return OcrOptions(
            text_score=float(self.min_score),
            min_chars=int(self.min_chars),
            drop_watermark=bool(self.drop_watermark),
            extra_watermarks=self.extra_watermarks or "",
            gap_ratio=float(self.gap_ratio),
            x_overlap=float(self.x_overlap),
        )


def _box_from_rec_boxes(b, polys=None) -> Optional[Tuple[int, int, int, int]]:
    """rec_boxes 的一条 → (x0,y0,x1,y1)。退化/缺失时退回 rec_polys 外接矩形。"""
    box = None
    if isinstance(b, (list, tuple)) and len(b) >= 4:
        try:
            x0, y0, x1, y1 = (float(v) for v in b[:4])
            if x1 > x0 and y1 > y0:
                box = (int(round(x0)), int(round(y0)),
                       int(round(x1)), int(round(y1)))
        except (TypeError, ValueError):
            box = None
    if box is None and polys:
        try:
            xs = [float(p[0]) for p in polys]
            ys = [float(p[1]) for p in polys]
            if xs and ys:
                box = (int(round(min(xs))), int(round(min(ys))),
                       int(round(max(xs))), int(round(max(ys))))
        except (TypeError, IndexError, ValueError):
            box = None
    if box is None:
        return None
    x0, y0, x1, y1 = box
    if x1 - x0 < 2 or y1 - y0 < 2:
        return None
    return box


def lines_from_result(result: dict) -> List[LineBox]:
    """从一页的 prunedResult 里取行框。

    `rec_texts` / `rec_boxes` / `rec_scores` 三个数组按下标对齐 —— 这是接口的
    约定，缺一个或长度不一致时按较短的那份截断（宁可少一条也别错位）。
    """
    texts = result.get("rec_texts") or []
    boxes = result.get("rec_boxes") or []
    polys = result.get("rec_polys") or []
    scores = result.get("rec_scores") or []
    n = min(len(texts), len(boxes))
    out: List[LineBox] = []
    for i in range(n):
        box = _box_from_rec_boxes(boxes[i],
                                  polys[i] if i < len(polys) else None)
        if box is None:
            continue
        text = str(texts[i] or "").strip()
        if not text:
            continue
        sc = float(scores[i]) if i < len(scores) else 1.0
        out.append(LineBox(box=box, text=text, score=sc))
    return out


def pages_from_jsonl(raw: str) -> List[Tuple[int, int, List[LineBox]]]:
    """jsonl（每行一页）→ [(宽, 高, 行框)]。

    注意结构是 `result.ocrResults[].prunedResult`（**不是** layoutParsingResults），
    尺寸在顶层的 `dataInfo`（**不在** prunedResult 里）。这两点和 paddle 引擎不同，
    是踩过才写下的。
    """
    out: List[Tuple[int, int, List[LineBox]]] = []
    for line in str(raw or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        result = obj.get("result") or {}
        info = result.get("dataInfo") or {}
        w = int(info.get("width") or 0)
        h = int(info.get("height") or 0)
        for page in result.get("ocrResults") or []:
            pr = page.get("prunedResult") or {}
            if pr:
                out.append((w, h, lines_from_result(pr)))
    return out


def page_lang(lines: Sequence[LineBox]) -> str:
    """整页文字拼一起判语种 —— 短文本逐条判会乱跳（"AH!" 判不出语种）。"""
    return detect_lang(" ".join(l.text for l in lines if l.text))


def lines_to_blocks(lines: Sequence[LineBox], w: int, h: int,
                    opt: Optional[PpOcrOptions] = None,
                    keep_sfx: bool = True) -> List[OcrBlock]:
    """行框 → 块。**走 group_lines 聚合**（行级框不聚合不能用）。

    聚合、去重、水印过滤、join 规则全部复用 manga18_ocr —— 那里的阈值是拿
    第 317 章真图量出来的，换个引擎没理由重算一套。

    置信度下限在**这里**先过一遍：本地引擎的 `text_score` 是直接交给 RapidOCR
    的识别器当参数用的，而我们这边没有那个钩子（在线服务已用它自己的阈值筛过），
    所以 `min_score` 必须自己实现 —— 否则这个开关会静默失效。
    """
    opt = opt or PpOcrOptions()
    kept = [ln for ln in lines if ln.score >= float(opt.min_score)]
    blocks = group_lines(kept, opt.ocr_options())
    if not keep_sfx:
        blocks = [b for b in blocks if b.kind != "sfx"]
    return blocks


def clamp_to_page(lines: Sequence[LineBox], w: int, h: int) -> List[LineBox]:
    """夹到画面内。夹完不成矩形的丢掉。"""
    out: List[LineBox] = []
    for ln in lines:
        x0, y0, x1, y1 = (int(v) for v in ln.box)
        x0, y0 = max(0, min(x0, w - 1)), max(0, min(y0, h - 1))
        x1, y1 = min(w, max(x1, 1)), min(h, max(y1, 1))
        if x1 - x0 < 2 or y1 - y0 < 2:
            continue
        out.append(LineBox(box=(x0, y0, x1, y1), text=ln.text, score=ln.score))
    return out


# --------------------------------------------------------------------------
# 传输层（与 manga18_paddleocr 同构：手写 multipart + 轮询，可注入替换）
# --------------------------------------------------------------------------

class HttpTransport:
    def __init__(self, opt: PpOcrOptions) -> None:
        self.opt = opt
        handlers: List[urllib.request.BaseHandler] = []
        if opt.proxy:
            handlers.append(urllib.request.ProxyHandler(
                {"http": opt.proxy, "https": opt.proxy}))
        else:
            handlers.append(urllib.request.ProxyHandler())
        self._opener = urllib.request.build_opener(*handlers)
        self.calls = 0

    def _open(self, req: urllib.request.Request,
              with_auth: bool = True) -> bytes:
        """发请求。with_auth=False 用于结果 JSONL —— 它是**预签名 URL**，
        带上 bearer 头反而会被对象存储判成 400（踩过）。"""
        last: Optional[Exception] = None
        for _ in range(max(1, self.opt.retries)):
            try:
                with self._opener.open(req, timeout=self.opt.timeout) as resp:
                    data = resp.read()
                self.calls += 1
                return data
            except urllib.error.HTTPError as e:
                body = b""
                try:
                    body = e.read()
                except Exception:  # noqa: BLE001
                    pass
                last = PpOcrError(f"HTTP {e.code} {e.reason}："
                                 f"{body[:200].decode('utf-8', 'replace')}")
                if 400 <= e.code < 500:
                    raise last
            except (urllib.error.URLError, OSError, TimeoutError) as e:
                last = e
        raise PpOcrError(f"{type(last).__name__}: {last}")

    def get_json(self, url: str, headers: Dict[str, str]) -> object:
        h = dict(headers)
        h.setdefault("User-Agent", "Mozilla/5.0")
        raw = self._open(urllib.request.Request(url, headers=h, method="GET"))
        return _loads(raw)

    def get_bytes(self, url: str, headers: Optional[Dict[str, str]] = None) -> bytes:
        """下载结果 JSONL。**不要带 Authorization** —— 预签名 URL 自带鉴权，
        再叠一个 bearer 头会被存储端拒掉（实测 400 Bad Request）。"""
        h = dict(headers or {})
        h.setdefault("User-Agent", "Mozilla/5.0")
        return self._open(urllib.request.Request(url, headers=h, method="GET"))

    def post_file(self, url: str, headers: Dict[str, str], fields: Dict[str, str],
                  path: Path) -> object:
        boundary = "----manga18ppocr" + uuid.uuid4().hex
        body = bytearray()
        for k, v in fields.items():
            body += f"--{boundary}\r\n".encode()
            body += (f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
                     ).encode()
            body += f"{v}\r\n".encode()
        body += f"--{boundary}\r\n".encode()
        body += (f'Content-Disposition: form-data; name="file"; '
                 f'filename="{path.name}"\r\n').encode()
        body += b"Content-Type: application/octet-stream\r\n\r\n"
        body += path.read_bytes()
        body += f"\r\n--{boundary}--\r\n".encode()

        h = dict(headers)
        h["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        h.setdefault("User-Agent", "Mozilla/5.0")
        req = urllib.request.Request(url, data=bytes(body), headers=h, method="POST")
        return _loads(self._open(req))


def _loads(raw: bytes) -> object:
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except json.JSONDecodeError as e:
        raise PpOcrError(f"接口返回的不是 JSON：{raw[:160]!r}") from e


# --------------------------------------------------------------------------
# 引擎
# --------------------------------------------------------------------------

class PpOcrEngine:
    """提交 → 轮询 → 取 jsonl。一个文件一个任务。并发交给翻译层，别在这开线程池。"""

    def __init__(self, opt: Optional[PpOcrOptions] = None, log=None,
                 http=None) -> None:
        self.opt = opt or PpOcrOptions()
        self.log = log or (lambda m: None)
        self.http = http or HttpTransport(self.opt)
        self.jobs = 0
        self.seconds = 0.0

    def _headers(self) -> Dict[str, str]:
        tok = self.opt.resolved_token()
        if not tok:
            raise PpOcrError(
                "没有 token。PP-OCRv6 是在线服务，需要一个访问令牌：\n"
                "  · 命令行：--paddle-token <token>\n"
                f"  · 或者设环境变量 {TOKEN_ENV}\n"
                "  · 在百度 AI Studio 的 PaddleOCR 服务页可以拿到")
        return {"Authorization": f"bearer {tok}"}

    def _optional(self) -> dict:
        # ocr 类任务认这几个开关；识别阈值用不上就不传（服务端有自己的默认）。
        return {
            "useDocOrientationClassify": False,
            "useDocUnwarping": False,
            "useTextlineOrientation": False,
        }

    def submit(self, path: Path) -> str:
        payload = self.http.post_file(
            self.opt.base_url, self._headers(),
            {"model": self.opt.model,
             "model_type": "ocr",          # 显式声明任务类型，别靠模型名去猜
             "optionalPayload": json.dumps(self._optional())},
            Path(path))
        data = (payload or {}).get("data") or {}
        job = data.get("jobId")
        if not job:
            raise PpOcrError(f"提交任务没拿到 jobId："
                             f"{json.dumps(payload, ensure_ascii=False)[:200]}")
        self.jobs += 1
        return str(job)

    def wait(self, job: str, on_tick=None) -> str:
        t0 = time.time()
        while True:
            payload = self.http.get_json(f"{self.opt.base_url}/{job}",
                                         self._headers())
            data = (payload or {}).get("data") or {}
            state = data.get("state")
            if state == "done":
                url = ((data.get("resultUrl") or {}).get("jsonUrl") or "")
                if not url:
                    raise PpOcrError(f"任务已完成但没给结果地址："
                                     f"{json.dumps(data, ensure_ascii=False)[:200]}")
                return url
            if state == "failed":
                raise PpOcrError(f"任务失败：{data.get('errorMsg') or '未知原因'}")
            if time.time() - t0 > self.opt.max_wait:
                raise PpOcrError(
                    f"任务等待超过 {self.opt.max_wait:.0f}s 仍未完成"
                    f"（实测单页耗时不稳，网络差时可以调大 --paddle-wait）")
            if on_tick:
                on_tick(state, data)
            time.sleep(max(0.5, float(self.opt.poll)))

    def read_lines(self, path: Path) -> Tuple[int, int, List[LineBox]]:
        """一页 → (宽, 高, 行框)。"""
        t0 = time.time()
        job = self.submit(path)
        url = self.wait(job)
        pages = pages_from_jsonl(
            self.http.get_bytes(url).decode("utf-8", "replace"))
        if not pages:
            raise PpOcrError(f"结果里没有页面数据：{path.name}")
        if len(pages) > 1:
            raise PpOcrError(f"一页返回了 {len(pages)} 个结果：{path.name}")
        w, h, lines = pages[0]
        if w <= 0 or h <= 0:
            raise PpOcrError(f"结果没给画面尺寸：{path.name}")
        self.seconds += time.time() - t0
        return w, h, clamp_to_page(lines, w, h)

    def read_blocks(self, path: Path, keep_sfx: bool = True
                    ) -> Tuple[str, List[OcrBlock], int]:
        """读一页并落成块，接口与另外两个识别引擎一致：(语种, 块, 切片数)。

        切片数恒为 1 —— 这个引擎**不做切片**（整页送，否则检测器缩放后小字消失）。
        """
        t0 = time.time()
        w, h, lines = self.read_lines(path)
        blocks = lines_to_blocks(lines, w, h, self.opt, keep_sfx=keep_sfx)
        lang = page_lang(lines)
        cost = time.time() - t0
        self.log(f"  · {path.name}：{len(lines)} 行 → {len(blocks)} 块（{cost:.1f}s）")
        if not blocks:
            self.log(f"    ⚠ {path.name} 一个文字块都没给出（{len(lines)} 行都被过滤/没检出）。")
        return lang, blocks, 1

    def check_token(self) -> None:
        """没有 token 时立刻给一句人话。上层在建引擎时先调它。"""
        self._headers()

    def probe(self) -> str:
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "probe.png"
            _write_probe_png(p)
            w, h, lines = self.read_lines(p)
        return (f"PP-OCRv6 可用（模型 {self.opt.model}，返回 {w}×{h}，"
                f"{len(lines)} 行）")


def _write_probe_png(path: Path) -> None:
    """造一张 320×200 的白图当探针输入（不画字，只验证链路能通）。"""
    try:
        from PIL import Image
        Image.new("RGB", (320, 200), (255, 255, 255)).save(path)
        return
    except Exception:  # noqa: BLE001
        pass
    import struct
    import zlib
    width = height = 8
    raw = b"".join(b"\x00" + b"\xff" * width for _ in range(height))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw))
           + chunk(b"IEND", b""))
    path.write_bytes(png)


# --------------------------------------------------------------------------
# 离线自检
# --------------------------------------------------------------------------

def _selftest() -> int:
    """只测纯逻辑：解析、成块、语种、token。不联网、不加载模型。

    挑的都是「算错了会静默给出错误结论」的地方：把 ocrResults 当成
    layoutParsingResults 会一个块都解析不出来（静默整页空白）；尺寸取错地方
    会把坐标全算歪；行框不聚合会变成碎片译文。
    """
    checks: List[Tuple[str, bool, object]] = []

    def ok(name: str, cond: bool, detail=None) -> None:
        checks.append((name, bool(cond), detail))

    # ---- 解析：真实返回结构（探测接口拿到的）----
    sample = {
        "rec_texts": ["HELLO THERE MY FRIEND", "LET ME SHOOT ONE LOAD"],
        "rec_scores": [0.981, 0.962],
        "rec_boxes": [[0, 39, 126, 52], [0, 94, 127, 107]],
        "rec_polys": [[[0, 39], [126, 39], [126, 52], [0, 52]],
                      [[0, 94], [127, 94], [127, 107], [0, 107]]],
    }
    lines = lines_from_result(sample)
    ok("解析：两条行框都读出来", len(lines) == 2, len(lines))
    ok("解析：坐标原样保留", lines[0].box == (0, 39, 126, 52), lines[0].box)
    ok("解析：置信度带上", abs(lines[0].score - 0.981) < 1e-6, lines[0].score)
    ok("解析：文本带上", lines[1].text == "LET ME SHOOT ONE LOAD", lines[1].text)

    # 数组长度不一致时按短的截断（宁可少一条也别错位）
    short = lines_from_result({"rec_texts": ["A", "B", "C"],
                               "rec_boxes": [[0, 0, 10, 10]],
                               "rec_scores": [0.9]})
    ok("解析：三个数组长度不一致时按短的截断（不错位）",
       len(short) == 1 and short[0].text == "A", [l.text for l in short])

    # 退化框/空文本要丢
    bad = lines_from_result({"rec_texts": ["X", "Y", ""],
                             "rec_boxes": [[10, 10, 10, 10], None, [0, 0, 5, 5]],
                             "rec_scores": [0.9, 0.9, 0.9]})
    ok("解析：退化框一律丢", len(bad) == 0, bad)

    # 只有 rec_polys 没有 rec_boxes 时退回外接矩形
    poly = lines_from_result({"rec_texts": ["HI"],
                              "rec_boxes": [None],
                              "rec_polys": [[[10, 20], [110, 22], [108, 90], [8, 88]]]})
    ok("解析：只有 rec_polys 时算外接矩形",
       poly and poly[0].box == (8, 20, 110, 90), poly[0].box if poly else None)

    # ---- jsonl：关键结构（ocrResults / dataInfo，不是 layoutParsingResults）----
    jsonl = json.dumps({"result": {
        "ocrResults": [{"prunedResult": sample}],
        "dataInfo": {"width": 600, "height": 160, "type": "image"}}},
        ensure_ascii=False)
    pages = pages_from_jsonl(jsonl + "\n")
    ok("jsonl：从 ocrResults 读出一页（关键：不是 layoutParsingResults）",
       len(pages) == 1 and len(pages[0][2]) == 2, len(pages))
    ok("jsonl：尺寸从 dataInfo 取（关键：不在 prunedResult 里）",
       pages and pages[0][0] == 600 and pages[0][1] == 160,
       (pages[0][0], pages[0][1]) if pages else None)
    ok("jsonl：坏行不炸", pages_from_jsonl("not json\n{}\n") == [])
    # 拿 paddle 的结构喂进来 → 应该解析不出行（证明我们没有把两者混用）
    pd_like = json.dumps({"result": {"layoutParsingResults": [
        {"prunedResult": {"width": 720, "height": 4727,
                          "parsing_res_list": [{"block_label": "text",
                                                "block_content": "AH!",
                                                "block_bbox": [1, 2, 3, 4]}]}}]}})
    ok("jsonl：paddle 的结构解析不出行（两种结构没混用）",
       pages_from_jsonl(pd_like) == [])

    # ---- 成块：**必须聚合**（行级框不聚合就是碎片）----
    bubble = [
        LineBox(box=(100, 100, 300, 130), text="NOW THAT WE", score=0.9),
        LineBox(box=(100, 132, 300, 162), text="ARE ALL WARMED", score=0.9),
        LineBox(box=(100, 164, 300, 194), text="UP AND READY", score=0.9),
    ]
    blocks = lines_to_blocks(bubble, 600, 800, PpOcrOptions())
    ok("成块：同气泡三行聚成一个块（关键：行级必须聚合）",
       len(blocks) == 1, [b.text for b in blocks])
    ok("成块：拼句时补空格", blocks and blocks[0].text == "NOW THAT WE ARE ALL WARMED UP AND READY",
       blocks[0].text if blocks else None)
    ok("成块：多行判为气泡", blocks and blocks[0].kind == "bubble",
       blocks[0].kind if blocks else None)

    # 两个相距很远的气泡不能被合并
    far = [
        LineBox(box=(100, 100, 300, 130), text="FIRST BUBBLE", score=0.9),
        LineBox(box=(100, 700, 300, 730), text="SECOND BUBBLE", score=0.9),
    ]
    ok("成块：相距很远的两块不被合并",
       len(lines_to_blocks(far, 600, 900, PpOcrOptions())) == 2,
       len(lines_to_blocks(far, 600, 900, PpOcrOptions())))

    # 水印 / 太短 / 纯符号
    wm = [
        LineBox(box=(10, 10, 200, 40), text="MANGA18.CLUB", score=0.9),
        LineBox(box=(10, 100, 300, 130), text="REAL LINE", score=0.9),
    ]
    ok("成块：水印不进块（关键：误判会删真台词，这里是该删的水印）",
       [b.text for b in lines_to_blocks(wm, 600, 400, PpOcrOptions())] == ["REAL LINE"],
       [b.text for b in lines_to_blocks(wm, 600, 400, PpOcrOptions())])
    keep_wm = lines_to_blocks(wm, 600, 400, PpOcrOptions(drop_watermark=False))
    ok("成块：关掉水印过滤时收进来", len(keep_wm) == 2, [b.text for b in keep_wm])

    # --no-sfx
    sfx = [LineBox(box=(10, 100, 200, 200), text="BANG", score=0.9)]
    ok("成块：--no-sfx 时拟声词被过滤",
       lines_to_blocks(sfx, 600, 400, PpOcrOptions(), keep_sfx=False) == [])
    ok("成块：默认保留拟声词",
       len(lines_to_blocks(sfx, 600, 400, PpOcrOptions())) == 1)

    # 低置信度阈值
    low = [LineBox(box=(10, 100, 300, 130), text="GARBAGE TEXT", score=0.2)]
    ok("成块：置信度低于下限的丢掉",
       lines_to_blocks(low, 600, 400, PpOcrOptions(min_score=0.5)) == [])

    # 越界夹回
    oob = clamp_to_page([LineBox(box=(-50, -50, 900, 99999), text="HI")], 600, 400)
    ok("夹紧：越界框被夹回画面内",
       oob and oob[0].box == (0, 0, 600, 400), oob[0].box if oob else None)

    # ---- 语种 ----
    ok("语种：整页英文判成 en",
       page_lang([LineBox(box=(0, 0, 10, 10), text="HELLO THERE MY FRIEND")]) == "en")
    ok("语种：短到判不出就留空（交给上层兜底）",
       page_lang([LineBox(box=(0, 0, 10, 10), text="AH")]) == "",
       page_lang([LineBox(box=(0, 0, 10, 10), text="AH")]))
    ok("语种：韩文判成 ko",
       page_lang([LineBox(box=(0, 0, 10, 10), text="안녕하세요 반갑습니다")]) == "ko")

    # ---- token ----
    old = os.environ.pop(TOKEN_ENV, None)
    try:
        ok("token：没配时 resolved_token 为空",
           PpOcrOptions().resolved_token() == "")
        eng = PpOcrEngine(PpOcrOptions(token=""), log=lambda m: None,
                          http=_EchoHttp())
        try:
            eng._headers()
            missing = False
        except PpOcrError as e:
            missing = "没有 token" in str(e) and TOKEN_ENV in str(e)
        ok("token：缺 token 时给人话（含怎么配），而不是等 401", missing)

        os.environ[TOKEN_ENV] = "from_env"
        ok("token：环境变量能兜底",
           PpOcrOptions().resolved_token() == "from_env")
        ok("token：显式参数优先于环境变量",
           PpOcrOptions(token="explicit").resolved_token() == "explicit")
    finally:
        os.environ.pop(TOKEN_ENV, None)
        if old is not None:
            os.environ[TOKEN_ENV] = old

    # ---- 请求体：model_type 必须带 ocr ----
    fake = _FakePp()
    eng = PpOcrEngine(PpOcrOptions(token="t", poll=0.001), log=lambda m: None,
                      http=fake)
    lang, blks, ns = eng.read_blocks(Path("001.jpg"))
    ok("端到端：假接口能跑通全链路", lang == "en" and ns == 1 and len(blks) == 1,
       f"lang={lang} n={len(blks)} blocks={[b.text[:12] for b in blks]}")
    ok("端到端：请求体带 model_type=ocr（关键：否则会被当 doc_parsing）",
       fake.last_fields.get("model_type") == "ocr", fake.last_fields)
    ok("端到端：水印在成块前就被挡掉",
       all("MANGA18" not in b.text for b in blks), [b.text for b in blks])
    ok("端到端：任务计数正确", eng.jobs == 1, eng.jobs)
    # 结果 JSONL 是预签名 URL，下载时不能带 bearer
    ok("端到端：下载结果时不带 Authorization（预签名 URL 会拒 bearer）",
       fake.result_auth is None, fake.result_auth)

    eng2 = PpOcrEngine(PpOcrOptions(token="t", poll=0.001), log=lambda m: None,
                       http=_FakePp(fail=True))
    ok("端到端：任务失败要抛错而不是静默返回空",
       _raises(eng2.read_blocks, Path("001.jpg")), "")
    eng3 = PpOcrEngine(PpOcrOptions(token="t", poll=0.001, max_wait=0.01),
                       log=lambda m: None, http=_FakePp(stuck=True))
    ok("端到端：卡住的任务会按时放弃",
       _raises(eng3.read_blocks, Path("001.jpg")), "")

    bad = [c for c in checks if not c[1]]
    for name, cond, detail in checks:
        mark = "√" if cond else "×"
        extra = ""
        if not cond and detail is not None:
            extra = f"\n        实际：{detail}"
        print(f"  {mark} {name}{extra}")
    print(f"\n  {len(checks) - len(bad)}/{len(checks)} 项通过")
    return 0 if not bad else 1


def _raises(fn, *a) -> bool:
    try:
        fn(*a)
    except Exception:  # noqa: BLE001
        return True
    return False


class _EchoHttp:
    def get_json(self, url, headers):
        return {}

    def get_bytes(self, url, headers=None):
        return b""

    def post_file(self, url, headers, fields, path):
        raise PpOcrError("不该走到这里")


class _FakePp:
    """假接口：把提交/轮询/取回三段都替换掉，离线跑全链路。"""

    def __init__(self, fail=False, stuck=False, payload=None):
        self.fail = fail
        self.stuck = stuck
        self.last_fields = {}
        self.result_auth = "sentinel"
        self.payload = payload if payload is not None else {
            "rec_texts": ["Read Comic 18+ Online For Free",
                          "MANGA18.CLUB",
                          "NOW THAT WE'RE ALL WARMED UP, LET'S GET DOWN TO BUSINESS..."],
            "rec_scores": [0.95, 0.93, 0.97],
            "rec_boxes": [[59, 66, 636, 196], [63, 373, 527, 431],
                          [187, 3812, 513, 4114]],
        }
        self.calls = 0
        self._http = HttpTransport(PpOcrOptions())

    def post_file(self, url, headers, fields, path):
        self.calls += 1
        self.last_fields = dict(fields)
        if "bearer " not in (headers.get("Authorization") or ""):
            raise PpOcrError("fake: 缺 Authorization")
        return {"code": 0, "data": {"jobId": "job-1"}}

    def get_json(self, url, headers):
        if self.fail:
            return {"data": {"state": "failed", "errorMsg": "fake 失败"}}
        if self.stuck:
            return {"data": {"state": "running"}}
        return {"data": {"state": "done",
                         "resultUrl": {"jsonUrl": "https://example.invalid/x.jsonl"}}}

    def get_bytes(self, url, headers=None):
        # 记录下载结果时带的 Authorization（应该永远为 None）
        self.result_auth = (headers or {}).get("Authorization")
        line = json.dumps({"result": {
            "ocrResults": [{"prunedResult": self.payload}],
            "dataInfo": {"width": 720, "height": 4727}}}, ensure_ascii=False)
        return (line + "\n").encode("utf-8")


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("--selftest", "selftest"):
        return _selftest()
    if args[0] == "--probe":
        opt = PpOcrOptions(token=os.environ.get(TOKEN_ENV, ""))
        if len(args) > 1:
            opt.token = args[1]
        print(PpOcrEngine(opt, log=lambda m: print(m)).probe())
        return 0
    print(__doc__)
    print("用法：\n"
          "  python manga18_ppocr.py --selftest         # 离线自检\n"
          "  python manga18_ppocr.py --probe <token>    # 探活\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
