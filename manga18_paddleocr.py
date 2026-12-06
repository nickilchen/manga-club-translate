# -*- coding: utf-8 -*-
"""PaddleOCR-VL 云端识别引擎 —— 第三个引擎。

用法：
    python manga18_dl.py translate <目录> --engine paddle --paddle-token <token>

和另外两个引擎的关系：

| | vision（视觉大模型） | ocr（本地 RapidOCR） | paddle（本模块） |
|---|---|---|---|
| 认字 | 模型看图 | 本机 CPU 跑 ONNX | 百度 AI Studio 在线服务 |
| 位置 | 模型给框 | **行级**框（要聚合）| **区域级**框 |
| 花钱 | 要 API Key | 零 | 零（要 token，有配额） |
| 联网 | 要 | 不要 | 要（实测大陆直连可用） |

## 这个引擎最关键的一条性质：它给的是「区域框」

PaddleOCR-VL 的在线服务是个**版面理解**管线：先用版面分析模型（PP-DocLayout）
圈出区域，再让 VLM 读每个区域。所以返回的 `block_bbox` 是**版面区域**的框，
不是行框。三条实测结论（第 317 章 27 页）：

1. 区域框**正好是我们要的粒度**。渲染层要的是「一个气泡一个框」——
   本地 OCR 得先把 6 个行框聚成一个气泡，而这里版面分析已经聚好了。
   所以本模块**不调用 `group_lines`**，直接把区域当块。

2. **只在版面分析把该块判成 `text` 时，框才是紧的。** 判成 `image` 的区域
   （人物特写、整格画面）如果也去读里面的字，返回的框就是整块画面 ——
   实测第 8 页有一块 720×2018，里面的 "Feels good!" 和 "LET ME SHOOT ONE
   LOAD FIRST...!" 共用一个框。拿这种框去抹字会把整格画面糊掉。
   所以 `keep_labels` 默认只收 `text`，别的标签一律丢弃并记日志。

3. **不要为了拿行框去切片。** 试过把长条漫切成 700px 小片再送，想让
   detector 看到的上下文变少、框收拢 —— 结果更糟：框照样大（556×395 装
   "tap ACK"），而且模型在纯画面片上开始**幻觉**，凭空吐出 "U"、"HARA"、
   "0" 这种不存在的文字，延迟也从 2.7s 抖到 89s。整页送反而最稳。

## 为什么识别质量更好，但覆盖面更窄

质量：同一页上本地 OCR 把 "AH!" 认成 "AHL"、把大小写搞乱，这里完全正确。
覆盖：本地 OCR 做的是纯文本检测，画面上的拟声词也能框出来；这里依赖版面
分析先圈出文字区域，整格都是画面时（第 3、8 页）**一个文字块都给不出**。
这不是 bug，是两条管线的性质差异，用 `--engine ocr` 可以互补。

## token

不要写死在仓库里。解析顺序：显式参数 > 环境变量 PADDLEOCR_TOKEN > 配置文件。
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from manga18_ocr import OcrBlock, detect_lang, guess_kind, is_watermark

JOB_URL = "https://paddleocr.aistudio-app.com/api/v2/ocr/jobs"
DEFAULT_MODEL = "PaddleOCR-VL-1.6"
TOKEN_ENV = "PADDLEOCR_TOKEN"

# 只有这几个版面标签才带「贴着文字」的框。
#
# `text` 是主力。`vertical_text` 是实测补进来的：第 317 章第 25 页有一整句对白
# 「WHAT DO YOU SAY... SHOULD I SHOOT A FEW MORE LOADS INSIDE YOU LIKE THIS...?」
# 躺在白气泡里，框（273×183）贴得正好，但被标成了 vertical_text（韩式竖排布局的
# 误判）。不收它就直接漏掉一句真台词 —— 漏真台词比多抹一块画面更不可接受。
#
# 其余标签一律丢，且**不是懒**，是逐条看过图的（第 317 章 27 页全部 87 个区域）：
#   · image / figure —— 框住整格画面（最大 720×2542），拿去抹字会把画面糊掉；
#   · doc_title —— 3 次，其中第 9 页框住 545×906 的整块画面（里面还有 ACK!/haang♡），
#     第 21 页虽然贴着一句 AAANG 但内容是纯拟声词，第 19 页框里是水印 + HAAK；
#   · paragraph_title —— 1 次，101×211 的框里装手写的 "Oh"，两个字却给 211px 高；
#   · footer / header —— 页脚水印（MANGA18FX.COM 之类）；
#   · table —— 1 次，框住整块画面。
# 也就是说：`text` 和 `vertical_text` 是「框贴着文字」的两个标签，其余都不是。
KEEP_LABELS = ("text", "vertical_text")
DROP_LABELS = ("image", "figure", "table", "chart", "seal", "footer",
               "header", "number", "footnote", "formula", "aside_text",
               "doc_title", "paragraph_title")


class PaddleError(RuntimeError):
    """接口层面的失败（token 无效、任务失败、超时）。消息要能直接给用户看。"""


# --------------------------------------------------------------------------
# 纯逻辑层：解析返回值、筛选区域 —— 不联网、不加载模型，可离线自检
# --------------------------------------------------------------------------

@dataclass
class RawRegion:
    """接口返回的一个版面区域，坐标是整页绝对像素。"""
    box: Tuple[int, int, int, int]
    text: str = ""
    label: str = ""
    score: float = 1.0
    order: int = 0

    def as_dict(self) -> dict:
        return {"box": list(self.box), "text": self.text, "label": self.label,
                "score": self.score, "order": self.order}


@dataclass
class PaddleOptions:
    """引擎参数。默认值都是拿真图跑出来的，别随手改。"""
    token: str = ""
    base_url: str = JOB_URL
    model: str = DEFAULT_MODEL
    # 让 VLM 也去读 image 区域里的字。注意：读了也不给细框（框还是整块画面），
    # 所以默认关掉 —— 开着只会多花时间。留着这个开关是为了排查问题。
    ocr_image_blocks: bool = False
    keep_labels: Tuple[str, ...] = KEEP_LABELS
    # 把 image 区域也当文字块收进来。**默认关**：框住整格画面，
    # 拿去做抹字会把画面糊掉。只在明确知道自己要什么时开。
    keep_image_regions: bool = False
    min_chars: int = 2
    drop_watermark: bool = True
    extra_watermarks: str = ""
    timeout: float = 60.0        # 单次 HTTP 超时
    max_wait: float = 300.0      # 一个任务最多等多久（实测单页 2.7~223s，差距极大）
    poll: float = 2.0            # 轮询间隔
    retries: int = 3             # 单次请求的重试次数
    proxy: str = ""

    def resolved_token(self) -> str:
        """token 解析：显式参数 > 环境变量。空串交给调用方报错。"""
        return (self.token or os.environ.get(TOKEN_ENV) or "").strip()


def norm_text(text: str) -> str:
    """把区域里的多行文本并成一行。

    接口给的是 `'Read Comic 18+ Online For Free\\nMANGA18.CLUB'` 这种按行拼的串。
    翻译和嵌字都只要一整段，行内换行会把译文切碎。

    顺带处理**跨行断词**：`'WARMED\\nUP'` 要拼成 `'WARMED UP'` 而不是
    `'WARMEDUP'`。英文断词带连字符时（`'SOME-\\nthing'`）把连字符也去掉，
    这跟本地 OCR 那边的 `_join_lines` 是同一个道理 —— 两处规则要一致，
    否则同一句话换个引擎就变了样。
    """
    if not text:
        return ""
    lines = [ln.strip() for ln in str(text).replace("\r", "\n").split("\n")]
    out = ""
    for ln in lines:
        if not ln:
            continue
        if not out:
            out = ln
        elif out.endswith("-"):
            out = out[:-1] + ln          # SOME- + thing → SOMEthing
        else:
            out += " " + ln
    return re.sub(r"\s{2,}", " ", out).strip()


def split_lines(text: str) -> List[str]:
    return [ln.strip() for ln in str(text or "").replace("\r", "\n").split("\n")
            if ln.strip()]


def box_from_polygon(points) -> Optional[Tuple[int, int, int, int]]:
    """多边形点集 → 外接矩形。接口在不同开关下给 bbox 或 polygon。"""
    try:
        xs = [float(p[0]) for p in points]
        ys = [float(p[1]) for p in points]
    except (TypeError, IndexError, ValueError):
        return None
    if not xs or not ys:
        return None
    return (int(round(min(xs))), int(round(min(ys))),
            int(round(max(xs))), int(round(max(ys))))


def _bbox_or_polygon(d: dict) -> Optional[Tuple[int, int, int, int]]:
    raw = d.get("block_bbox") or d.get("bbox")
    if isinstance(raw, (list, tuple)) and len(raw) >= 4:
        try:
            x0, y0, x1, y1 = (float(v) for v in raw[:4])
        except (TypeError, ValueError):
            return None
        if not (x1 > x0 and y1 > y0):
            return None
        return (int(round(x0)), int(round(y0)), int(round(x1)), int(round(y1)))
    poly = d.get("block_polygon_points") or d.get("polygon_points")
    if poly:
        return box_from_polygon(poly)
    return None


def clamp_box(box: Tuple[int, int, int, int], w: int,
              h: int) -> Optional[Tuple[int, int, int, int]]:
    """夹到画面内。越界或夹完不成矩形的返回 None。"""
    x0, y0, x1, y1 = (int(v) for v in box)
    x0, y0 = max(0, min(x0, w - 1)), max(0, min(y0, h - 1))
    x1, y1 = min(w, max(x1, 1)), min(h, max(y1, 1))
    if x1 - x0 < 2 or y1 - y0 < 2:
        return None
    return (x0, y0, x1, y1)


def regions_from_result(result: dict) -> List[RawRegion]:
    """从一页的 prunedResult 里取区域。

    优先用 `parsing_res_list`（带 block_label，能按标签筛）；
    它缺席时退回 `layout_det_res.boxes`（只有 bbox + label，没文字）。
    """
    out: List[RawRegion] = []
    items = result.get("parsing_res_list") or []
    for i, b in enumerate(items):
        if not isinstance(b, dict):
            continue
        box = _bbox_or_polygon(b)
        if box is None:
            continue
        out.append(RawRegion(
            box=box,
            text=str(b.get("block_content") or b.get("content") or ""),
            label=str(b.get("block_label") or b.get("label") or "").strip().lower(),
            score=float(b.get("score") or b.get("block_score") or 1.0),
            order=int(b.get("block_order") or i),
        ))
    if out:
        return out
    for i, b in enumerate((result.get("layout_det_res") or {}).get("boxes") or []):
        if not isinstance(b, dict):
            continue
        box = _bbox_or_polygon({"bbox": b.get("coordinate") or b.get("bbox")})
        if box is None:
            continue
        out.append(RawRegion(box=box, text="", label=str(b.get("label") or "").lower(),
                             score=float(b.get("score") or 1.0), order=i))
    return out


def results_from_jsonl(raw: str) -> List[dict]:
    """jsonl（每行一页）→ 每页的 prunedResult 列表。

    `layoutParsingResults` 通常只有一项（一个文件一页）。长条漫整页送进去
    也是一项 —— 不要按 markdown 里的分页符去切，坐标会全乱。
    """
    out: List[dict] = []
    for line in str(raw or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        result = obj.get("result") or {}
        pages = result.get("layoutParsingResults") or []
        for p in pages:
            pr = p.get("prunedResult") or {}
            if pr:
                out.append(pr)
    return out


def filter_regions(regions: Sequence[RawRegion], opt: PaddleOptions
                   ) -> Tuple[List[RawRegion], Dict[str, int]]:
    """按标签筛区域，返回 (保留的, 丢弃原因计数)。

    标签是唯一一条**可靠**的判据。试过别的都不行：

    · 「框比文字大太多」——用区域宽 / 每行字数估字宽，判不出来。第 27 页
      `'I'VE...'` 在 559×223 的框里（6 个字符），字宽算出 93px，看着离谱，
      但它就是一句正常台词躺在宽气泡里。误杀。
    · 「带宽 / 行数估行高」——接口给的文本**不保证按视觉行换行**。第 1 页
      那个气泡里排了 4 行，`block_content` 里却一个换行都没有，于是行高
      算出 302px，同样误杀。
    · 「框面积占整页比例」——第 8 页 566×481 的框只占整页 8%，照样是块画面。

    而标签判据在这些页上全对：紧框的区域一律是 `text`，框住画面的
    一律是 `image`。所以就用它，简单且没有误伤。
    """
    keep: List[RawRegion] = []
    drop: Dict[str, int] = {}

    def bump(k: str) -> None:
        drop[k] = drop.get(k, 0) + 1

    for r in regions:
        label = (r.label or "").strip().lower()
        text = norm_text(r.text)
        if opt.keep_image_regions:
            ok_label = bool(label) or True
        else:
            ok_label = label in tuple(opt.keep_labels)
        if not ok_label:
            bump(f"标签 {label or '(空)'}")
            continue
        if len(text) < int(opt.min_chars):
            bump("文字太短")
            continue
        if opt.drop_watermark and is_watermark(text, opt.extra_watermarks):
            bump("站点水印")
            continue
        keep.append(RawRegion(box=r.box, text=text, label=label,
                              score=r.score, order=r.order))
    return keep, drop


def regions_to_blocks(regions: Sequence[RawRegion], w: int, h: int,
                      opt: Optional[PaddleOptions] = None,
                      keep_sfx: bool = True) -> List[OcrBlock]:
    """区域 → 块。**不聚合**（区域本身就是气泡粒度），但要做语种内的杂项清理。"""
    opt = opt or PaddleOptions()
    kept, _drop = filter_regions(regions, opt)
    out: List[OcrBlock] = []
    for r in kept:
        box = clamp_box(r.box, w, h)
        if box is None:
            continue
        n_lines = max(1, len(split_lines(r.text)))
        kind = guess_kind(r.text, n_lines)
        if kind == "sfx" and not keep_sfx:
            continue
        out.append(OcrBlock(box=box, text=r.text, zh="", kind=kind,
                            score=float(r.score or 1.0), lines=n_lines))
    out.sort(key=lambda b: (b.box[1], b.box[0]))
    return out


def page_lang(regions: Sequence[RawRegion]) -> str:
    """整页文字拼一起判语种 —— 短文本逐条判会乱跳（"AH!" 判不出语种）。"""
    return detect_lang("\n".join(r.text for r in regions if r.text))


# --------------------------------------------------------------------------
# 传输层
# --------------------------------------------------------------------------

class HttpTransport:
    """手写 multipart + 轮询。可注入替换，离线测试用。"""

    def __init__(self, opt: PaddleOptions) -> None:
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
            except urllib.error.HTTPError as e:
                body = b""
                try:
                    body = e.read()
                except Exception:  # noqa: BLE001
                    pass
                last = PaddleError(f"HTTP {e.code} {e.reason}："
                                   f"{body[:200].decode('utf-8', 'replace')}")
                if 400 <= e.code < 500:      # 4xx 重试没意义（token 错、图不合法）
                    raise last
            except (urllib.error.URLError, OSError, TimeoutError) as e:
                last = e
        raise PaddleError(f"{type(last).__name__}: {last}")

    def get_json(self, url: str, headers: Dict[str, str]) -> object:
        h = dict(headers)
        h.setdefault("User-Agent", "Mozilla/5.0")
        raw = self._open(urllib.request.Request(url, headers=h, method="GET"))
        return _loads(raw)

    def get_bytes(self, url: str) -> bytes:
        return self._open(urllib.request.Request(
            url, headers={"User-Agent": "Mozilla/5.0"}, method="GET"))

    def post_file(self, url: str, headers: Dict[str, str], fields: Dict[str, str],
                  path: Path) -> object:
        boundary = "----manga18paddle" + uuid.uuid4().hex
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
        raise PaddleError(f"接口返回的不是 JSON：{raw[:160]!r}") from e


# --------------------------------------------------------------------------
# 引擎
# --------------------------------------------------------------------------

class PaddleEngine:
    """提交 → 轮询 → 取 jsonl。一个文件一个任务。

    并发**不在这里做**：翻译层已经按 `--jobs` 用线程池并行调用 `read_blocks`，
    这里再开一层只会把配额和带宽同时打满。单独用这个模块时自己并发。
    """

    def __init__(self, opt: Optional[PaddleOptions] = None, log=None,
                 http=None) -> None:
        self.opt = opt or PaddleOptions()
        self.log = log or (lambda m: None)
        self.http = http or HttpTransport(self.opt)
        self.jobs = 0            # 累计提交的任务数
        self.seconds = 0.0

    # -- 内部 -----------------------------------------------------------
    def _headers(self) -> Dict[str, str]:
        tok = self.opt.resolved_token()
        if not tok:
            raise PaddleError(
                "没有 token。PaddleOCR-VL 是在线服务，需要一个访问令牌：\n"
                "  · 命令行：--paddle-token <token>\n"
                f"  · 或者设环境变量 {TOKEN_ENV}\n"
                "  · 在百度 AI Studio 的 PaddleOCR-VL 服务页可以拿到")
        return {"Authorization": f"bearer {tok}"}

    def _optional(self) -> dict:
        return {
            "useDocOrientationClassify": False,
            "useDocUnwarping": False,
            "useChartRecognition": False,
            "useOcrForImageBlock": bool(self.opt.ocr_image_blocks),
        }

    def submit(self, path: Path) -> str:
        payload = self.http.post_file(
            self.opt.base_url, self._headers(),
            {"model": self.opt.model,
             "optionalPayload": json.dumps(self._optional())},
            Path(path))
        data = (payload or {}).get("data") or {}
        job = data.get("jobId")
        if not job:
            raise PaddleError(f"提交任务没拿到 jobId："
                              f"{json.dumps(payload, ensure_ascii=False)[:200]}")
        self.jobs += 1
        return str(job)

    def wait(self, job: str, on_tick=None) -> str:
        """轮询到完成，返回 jsonl 的地址。"""
        t0 = time.time()
        while True:
            payload = self.http.get_json(f"{self.opt.base_url}/{job}",
                                         self._headers())
            data = (payload or {}).get("data") or {}
            state = data.get("state")
            if state == "done":
                url = ((data.get("resultUrl") or {}).get("jsonUrl") or "")
                if not url:
                    raise PaddleError(f"任务已完成但没给结果地址："
                                      f"{json.dumps(data, ensure_ascii=False)[:200]}")
                return url
            if state == "failed":
                raise PaddleError(f"任务失败：{data.get('errorMsg') or '未知原因'}")
            if time.time() - t0 > self.opt.max_wait:
                raise PaddleError(
                    f"任务等待超过 {self.opt.max_wait:.0f}s 仍未完成"
                    f"（实测单页 2.7~223s 都有，网络差时可以调大 --paddle-wait）")
            if on_tick:
                on_tick(state, data)
            time.sleep(max(0.5, float(self.opt.poll)))

    def read_regions(self, path: Path) -> Tuple[int, int, List[RawRegion]]:
        """一页 → (宽, 高, 区域)。"""
        t0 = time.time()
        job = self.submit(path)
        url = self.wait(job)
        pages = results_from_jsonl(self.http.get_bytes(url).decode("utf-8", "replace"))
        if not pages:
            raise PaddleError(f"结果里没有页面数据：{path.name}")
        if len(pages) > 1:
            # 整页送进去时不该发生。真发生了说明传的是多页文档，
            # 而我们的坐标映射只按第一页算 —— 直接报出来，别静默取错。
            raise PaddleError(f"一页返回了 {len(pages)} 个结果：{path.name}")
        pr = pages[0]
        w = int(pr.get("width") or 0)
        h = int(pr.get("height") or 0)
        if w <= 0 or h <= 0:
            raise PaddleError(f"结果没给画面尺寸：{path.name}")
        self.seconds += time.time() - t0
        return w, h, regions_from_result(pr)

    # -- 对外 -----------------------------------------------------------
    def read_blocks(self, path: Path, keep_sfx: bool = True
                    ) -> Tuple[str, List[OcrBlock], int]:
        """读一页并落成块，接口与本地 OCR 引擎一致：(语种, 块, 切片数)。

        切片数恒为 1 —— 这个引擎**不做切片**（见模块 docstring 第 3 条）。
        """
        t0 = time.time()
        w, h, regions = self.read_regions(path)
        kept, drop = filter_regions(regions, self.opt)
        blocks = regions_to_blocks(regions, w, h, self.opt, keep_sfx=keep_sfx)
        lang = page_lang(kept)
        cost = time.time() - t0

        detail = ""
        if drop:
            detail = "，丢 " + "/".join(f"{k}×{v}" for k, v in
                                        sorted(drop.items(), key=lambda kv: -kv[1]))
        self.log(f"  · {path.name}：{len(regions)} 区域 → {len(blocks)} 块"
                 f"（{cost:.1f}s）{detail}")
        if not blocks:
            self.log(f"    ⚠ {path.name} 一个文字块都没给出。这个引擎只在版面分析"
                     f"圈出文字区域时才有框；整格是画面（拟声词直接压在画上）的页"
                     f"会拿不到东西，换 --engine ocr 可以补上。")
        return lang, blocks, 1

    def check_token(self) -> None:
        """没有 token 时立刻给一句人话。上层在建引擎时先调它。"""
        self._headers()

    def probe(self) -> str:
        """探活：提交一张自制的小图，确认 token 和链路都通。"""
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "probe.png"
            _write_probe_png(p)
            w, h, regions = self.read_regions(p)
        return f"PaddleOCR-VL 可用（模型 {self.opt.model}，返回 {w}×{h}，{len(regions)} 区域）"


def _write_probe_png(path: Path) -> None:
    """造一张 320×200 的白图当探针输入。

    不画字：一是不想为探针找一个字体文件，二是空白图正好能验证
    「接口通、任务跑完、返回结构能解析」这条链路，不依赖识别结果。
    """
    try:
        from PIL import Image
        Image.new("RGB", (320, 200), (255, 255, 255)).save(path)
        return
    except Exception:  # noqa: BLE001
        pass
    # 没有 Pillow 就手写一张最小 PNG（全白 8×8，灰度），避免为一个探针引入依赖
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
    """只测纯逻辑：解析、筛选、拼接、语种。不联网、不加载模型。

    挑的都是「算错了会静默给出错误结论」的地方：
    收了 image 区域会把整格画面糊掉、拼错断词会译出怪句子、
    水印漏网会多糊一块字、token 没配好要报人话而不是 401。
    """
    checks: List[Tuple[str, bool, object]] = []

    def ok(name: str, cond: bool, detail=None) -> None:
        checks.append((name, bool(cond), detail))

    def box(x0, y0, w, h):
        return (x0, y0, x0 + w, y0 + h)

    # ---- 文本拼接（跨行断词）----
    ok("拼接：普通换行拼成一句",
       norm_text("NOW THAT WE'RE ALL\nWARMED UP") == "NOW THAT WE'RE ALL WARMED UP",
       norm_text("NOW THAT WE'RE ALL\nWARMED UP"))
    ok("拼接：跨行断词不留连字符",
       norm_text("SOME-\nthing") == "SOMEthing", norm_text("SOME-\nthing"))
    ok("拼接：空行不留双空格",
       norm_text("Feels good!\n\nLET ME SHOOT ONE") == "Feels good! LET ME SHOOT ONE",
       norm_text("Feels good!\n\nLET ME SHOOT ONE"))
    ok("拼接：空串安全", norm_text("") == "" and norm_text(None) == "")
    ok("行拆分：空行丢掉",
       split_lines("A\n\n\nB\n") == ["A", "B"], split_lines("A\n\n\nB\n"))

    # ---- 返回值解析 ----
    sample = {
        "page_count": None, "width": 720, "height": 4727,
        "parsing_res_list": [
            {"block_label": "text", "block_content": "AH!",
             "block_bbox": [40, 1936, 216, 2155], "block_id": 3, "block_order": 4},
            {"block_label": "text", "block_content": "MANGA18FX.COM",
             "block_bbox": [63, 373, 527, 431], "block_id": 1, "block_order": 2},
            {"block_label": "image", "block_content": "HAAK!",
             "block_bbox": [22, 3333, 557, 4296], "block_id": 9, "block_order": 9},
        ],
    }
    rs = regions_from_result(sample)
    ok("解析：三个区域都读出来", len(rs) == 3, len(rs))
    ok("解析：bbox 原样保留", rs[0].box == (40, 1936, 216, 2155), rs[0].box)
    ok("解析：标签转小写", rs[2].label == "image", rs[2].label)

    poly_only = {"parsing_res_list": [
        {"block_label": "text", "block_content": "HI",
         "block_polygon_points": [[10, 20], [110, 22], [108, 90], [8, 88]]}]}
    ok("解析：只有多边形时算外接矩形",
       regions_from_result(poly_only)[0].box == (8, 20, 110, 90),
       regions_from_result(poly_only)[0].box)

    det_only = {"layout_det_res": {"boxes": [
        {"label": "text", "score": 0.9, "coordinate": [1, 2, 30, 40]}]}}
    ok("解析：退回 layout_det_res",
       regions_from_result(det_only)[0].box == (1, 2, 30, 40))

    bad_bbox = {"parsing_res_list": [
        {"block_label": "text", "block_content": "X", "block_bbox": [10, 10, 10, 10]},
        {"block_label": "text", "block_content": "Y", "block_bbox": None},
        {"block_label": "text", "block_content": "Z",
         "block_bbox": [10, 10, 20, 5]}]}     # y 反了
    ok("解析：退化框（零宽/反向/空）一律丢弃",
       regions_from_result(bad_bbox) == [], regions_from_result(bad_bbox))

    jsonl = ('{"result": {"layoutParsingResults": ['
             '{"prunedResult": {"width": 10, "height": 20}}]}}\n'
             '\n'
             '{"result": {"layoutParsingResults": ['
             '{"prunedResult": {"width": 30, "height": 40}}]}}\n')
    got = results_from_jsonl(jsonl)
    ok("jsonl：每行一页都读出来，空行跳过", len(got) == 2 and got[1]["width"] == 30,
       [g.get("width") for g in got])
    ok("jsonl：坏行不炸", results_from_jsonl("not json\n{}\n") == [])

    # ---- 标签筛选（这是最关键的一条）----
    regions = [
        RawRegion(box=box(40, 1936, 176, 219), text="AH!", label="text"),
        RawRegion(box=box(0, 939, 720, 2018),
                  text="Feels good!\nLET ME SHOOT ONE", label="image"),
        RawRegion(box=box(63, 373, 464, 58), text="MANGA18FX.COM", label="text"),
    ]
    opt = PaddleOptions()
    kept, drop = filter_regions(regions, opt)
    ok("筛选：text 区域保留", [r.text for r in kept] == ["AH!"], [r.text for r in kept])
    ok("筛选：image 区域丢弃（关键：它的框是整格画面）",
       any(k.startswith("标签") for k in drop), drop)

    kept2, _ = filter_regions(regions, PaddleOptions(keep_image_regions=True))
    ok("筛选：keep_image_regions=True 时才收 image",
       len(kept2) == 2, [r.text for r in kept2])

    # vertical_text 是实测补进白名单的：第 25 页一整句对白被标成这个标签，
    # 框贴着气泡。不收就漏一句真台词。
    vt, _ = filter_regions(
        [RawRegion(box=box(276, 2, 273, 183), label="vertical_text",
                   text="WHAT DO YOU SAY... SHOULD I SHOOT A FEW MORE LOADS INSIDE YOU LIKE THIS...?")],
        PaddleOptions())
    ok("筛选：vertical_text 要收（实测它可能是整句真台词）",
       len(vt) == 1, [r.label for r in vt])
    # doc_title / paragraph_title 是逐条看过图之后决定丢的（框住画面 / 纯拟声）
    bad_labels, _ = filter_regions(
        [RawRegion(box=box(129, 1692, 545, 906), label="doc_title", text="talk! haang"),
         RawRegion(box=box(49, 739, 101, 211), label="paragraph_title", text="Oh")],
        PaddleOptions())
    ok("筛选：doc_title / paragraph_title 仍然丢（框住画面或框远大于字）",
       bad_labels == [], [r.label for r in bad_labels])

    kept3, drop3 = filter_regions(
        [RawRegion(box=box(0, 0, 100, 40), text="MANGA18.CLUB", label="text"),
         RawRegion(box=box(0, 0, 100, 40), text="A", label="text"),
         RawRegion(box=box(0, 0, 100, 40), text="...", label="text")],
        PaddleOptions())
    ok("筛选：水印不进来（关键：误判会删真台词，这里是该删的水印）",
       kept3 == [], [r.text for r in kept3])
    ok("筛选：太短的和纯符号都丢（三条各记一笔原因）",
       sum(drop3.values()) == 3, drop3)

    # ---- 区域 → 块 ----
    blocks = regions_to_blocks(
        [RawRegion(box=box(40, 1936, 176, 219), text="Smack", label="text"),
         RawRegion(box=box(187, 3812, 326, 302), label="text",
                   text="NOW THAT WE'RE ALL WARMED UP, LET'S GET DOWN TO BUSINESS..."),
         RawRegion(box=box(0, 939, 720, 2018), text="HAAK!", label="image")],
        720, 4727, PaddleOptions())
    ok("成块：只留 text，且按从上到下排",
       [b.text[:5] for b in blocks] == ["Smack", "NOW T"],
       [b.text[:8] for b in blocks])
    ok("成块：短、无句读的判成拟声词", blocks[0].kind == "sfx", blocks[0].kind)
    ok("成块：长句判成气泡", blocks[1].kind == "bubble", blocks[1].kind)
    # "AH!" 结尾是句末标点，共享的 guess_kind 把它判成 bubble —— 这是既有行为
    # （"NO!" / "HAAAK!" 同理）。kind 只影响 --no-sfx 这一个开关，所以不改它。
    ok("成块：'AH!' 按既有规则算气泡（有句末标点）",
       regions_to_blocks([RawRegion(box=box(40, 1936, 176, 219), text="AH!",
                                    label="text")],
                         720, 4727, PaddleOptions())[0].kind == "bubble")

    no_sfx = regions_to_blocks(
        [RawRegion(box=box(40, 1936, 176, 219), text="Smack", label="text")],
        720, 4727, PaddleOptions(), keep_sfx=False)
    ok("成块：--no-sfx 时拟声词被过滤", no_sfx == [], no_sfx)

    oob = regions_to_blocks(
        [RawRegion(box=(-50, -50, 900, 99999), text="HELLO THERE FRIEND",
                   label="text")], 720, 4727, PaddleOptions())
    ok("成块：越界框被夹回画面内",
       oob and oob[0].box == (0, 0, 720, 4727), oob[0].box if oob else None)

    # ---- 语种 ----
    ok("语种：整页英文判成 en",
       page_lang([RawRegion(box=box(0, 0, 10, 10), text="HELLO THERE MY FRIEND",
                            label="text")]) == "en")
    ok("语种：短到判不出就留空（交给上层兜底）",
       page_lang([RawRegion(box=box(0, 0, 10, 10), text="AH", label="text")]) == "",
       page_lang([RawRegion(box=box(0, 0, 10, 10), text="AH", label="text")]))
    ok("语种：韩文判成 ko",
       page_lang([RawRegion(box=box(0, 0, 10, 10), text="안녕하세요 반갑습니다",
                            label="text")]) == "ko")

    # ---- token ----
    old = os.environ.pop(TOKEN_ENV, None)
    try:
        ok("token：没配时 resolved_token 为空",
           PaddleOptions().resolved_token() == "")
        # 这条必须在设环境变量之前测 —— 否则环境变量会兜底，测不到「缺 token」
        eng = PaddleEngine(PaddleOptions(token=""), log=lambda m: None,
                           http=_EchoHttp())
        try:
            eng._headers()
            missing = False
        except PaddleError as e:
            missing = "没有 token" in str(e) and TOKEN_ENV in str(e)
        ok("token：缺 token 时给人话（含怎么配），而不是等 401", missing)

        os.environ[TOKEN_ENV] = "from_env"
        ok("token：环境变量能兜底",
           PaddleOptions().resolved_token() == "from_env")
        ok("token：显式参数优先于环境变量",
           PaddleOptions(token="explicit").resolved_token() == "explicit")
    finally:
        os.environ.pop(TOKEN_ENV, None)
        if old is not None:
            os.environ[TOKEN_ENV] = old

    # ---- 端到端（假接口）----
    fake = _FakePaddle()
    eng = PaddleEngine(PaddleOptions(token="t", poll=0.001), log=lambda m: None,
                       http=fake)
    lang, blks, ns = eng.read_blocks(Path("001.jpg"))
    ok("端到端：假接口能跑通全链路", lang == "en" and ns == 1 and len(blks) == 2,
       f"lang={lang} n={len(blks)} blocks={[b.text[:10] for b in blks]}")
    ok("端到端：水印在成块前就被挡掉",
       all("MANGA18" not in b.text for b in blks), [b.text for b in blks])
    ok("端到端：任务计数正确", eng.jobs == 1, eng.jobs)

    # 任务失败要能报出来，不能被当成「这页没文字」静默吞掉
    eng2 = PaddleEngine(PaddleOptions(token="t", poll=0.001), log=lambda m: None,
                        http=_FakePaddle(fail=True))
    ok("端到端：任务失败要抛错而不是静默返回空",
       _raises(eng2.read_blocks, Path("001.jpg")), "")
    # 超时同理
    eng3 = PaddleEngine(PaddleOptions(token="t", poll=0.001, max_wait=0.01),
                        log=lambda m: None, http=_FakePaddle(stuck=True))
    ok("端到端：卡住的任务会按时放弃",
       _raises(eng3.read_blocks, Path("001.jpg")), "")

    # ---- 结果汇总 ----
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

    def get_bytes(self, url):
        return b""

    def post_file(self, url, headers, fields, path):
        raise PaddleError("不该走到这里")


class _FakePaddle:
    """假接口：把提交/轮询/取回三段都替换掉，离线跑全链路。"""

    def __init__(self, fail=False, stuck=False, payload=None):
        self.fail = fail
        self.stuck = stuck
        self.payload = payload if payload is not None else {
            "width": 720, "height": 4727,
            "parsing_res_list": [
                {"block_label": "text",
                 "block_content": "Read Comic 18+ Online For Free\nMANGA18.CLUB",
                 "block_bbox": [59, 66, 636, 196], "block_order": 1},
                {"block_label": "text", "block_content": "AH!",
                 "block_bbox": [40, 1936, 216, 2155], "block_order": 2},
                {"block_label": "text",
                 "block_content": "NOW THAT WE'RE ALL WARMED UP, LET'S GET DOWN TO BUSINESS...",
                 "block_bbox": [187, 3812, 513, 4114], "block_order": 3},
                {"block_label": "image", "block_content": "HAAK!",
                 "block_bbox": [22, 3333, 557, 4296], "block_order": 4},
            ]}
        self.calls = 0

    def post_file(self, url, headers, fields, path):
        self.calls += 1
        if "bearer " not in (headers.get("Authorization") or ""):
            raise PaddleError("fake: 缺 Authorization")
        return {"code": 0, "data": {"jobId": "job-1"}}

    def get_json(self, url, headers):
        if self.fail:
            return {"data": {"state": "failed", "errorMsg": "fake 失败"}}
        if self.stuck:
            return {"data": {"state": "running"}}
        return {"data": {"state": "done",
                         "resultUrl": {"jsonUrl": "https://example.invalid/x.jsonl"}}}

    def get_bytes(self, url):
        line = json.dumps({"result": {"layoutParsingResults": [
            {"prunedResult": self.payload}]}}, ensure_ascii=False)
        return (line + "\n").encode("utf-8")


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("--selftest", "selftest"):
        return _selftest()
    if args[0] == "--probe":
        opt = PaddleOptions(token=os.environ.get(TOKEN_ENV, ""))
        if len(args) > 1:
            opt.token = args[1]
        print(PaddleEngine(opt, log=lambda m: print(m)).probe())
        return 0
    print(__doc__)
    print("用法：\n"
          "  python manga18_paddleocr.py --selftest         # 离线自检\n"
          "  python manga18_paddleocr.py --probe <token>    # 探活\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
