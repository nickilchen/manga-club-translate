#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
漫画翻译模块：把已缓存的漫画页「识别 + 翻译成中文」，并把译文嵌回图上（熟肉）。

两种引擎，用 --engine 切换
--------------------------
* **vision**（默认）：走 OpenAI 兼容的视觉大模型接口，一次调用同时完成「识图」
  和「翻译」。模型能看到气泡位置和画面语境，断句、人称、语气都更准。
  通义千问 qwen-vl、智谱 GLM-4V、Gemini、OpenAI、硅基流动、本地 Ollama 都能接。
  **按图计费**：一章几十页下来是几毛到几块。
* **ocr**：本地 RapidOCR 识别 + 免费翻译接口。识别在 CPU 上跑，翻译走免 key 的
  公开接口，**零成本**（只有电费）。代价是失去上下文（接口看到的是孤立句子，
  人名代词容易乱）和拟声词（手绘艺术字识别不出来）。
  需要装一次：pip install rapidocr-onnxruntime（见 manga18_ocr.py）。

另外还有三条「识别在别处、翻译走免费接口」的引擎（paddle / ppocr / umi），
以及一条「识别 + 翻译 + 回填都在本机服务里」的引擎：

* **local**：把 manga-ocr（https://github.com/nickilchen/manga-ocr）那个本地
  FastAPI 服务接进来 —— PP-OCRv5 识别 + OPUS-MT/NLLB 离线翻译 + 气泡擦除回填，
  **零密钥、不联网、译文由服务端直接给**。它和别的引擎最大的不同是「不用我们再
  翻一遍」，所以不走免费翻译链（见 `_ask_page_local`）。
  用 `--local-render service` 还能直接拿服务端回填好的成品图。

两条路共用同一套下游：抹字、嵌字、缓存、译文 TXT/JSON 全都只认 Block 结构，
所以换引擎不用改渲染层一个字（`_ask_page` 是唯一分岔点）。

其余设计要点
------------
* 请求只用标准库 urllib，不需要 requests。
* 嵌字（把中文贴回原图）需要 Pillow；不装 Pillow 时仍可用 --mode text/json。
* 长条漫会自动**竖直切片**再翻译（一次把两万像素高的图塞给模型效果很差），
  切片之间留重叠，靠「核心区」去重，避免同一个气泡被翻译两遍。
* 翻译结果按「图片内容哈希 + 引擎」缓存，改字体大小重排不会重复花钱。

命令行
------
  # 视觉引擎（要 API Key）
  python manga18_translate.py <目录> --provider qwen --api-key sk-x

  # 本地零成本引擎（不用 Key）
  python manga18_translate.py <目录> --engine ocr --mt tencent

从主程序调用：python manga18_dl.py translate <漫画地址或本地目录>
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import socket
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# 复用下载器里的通用小工具（那边不会反向依赖本模块，不存在循环导入）
sys.path.insert(0, str(Path(__file__).resolve().parent))
import manga18_dl as dl  # noqa: E402

# --------------------------------------------------------------------------
# 常量
# --------------------------------------------------------------------------

PROMPT_VERSION = "v3"          # 改提示词或输出结构时递增，可让旧缓存自动失效

IMG_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".bmp")

DEFAULT_API_BASE = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-4o-mini"

OUT_DIR_NAME = "_zh"           # 嵌字结果放在章节目录下的这个子目录
CACHE_NAME = ".translate_cache.json"
TEXT_NAME = "译文.txt"
JSON_NAME = "译文.json"

# 常见服务商的接入参数，用 --provider 一键切换
PROVIDERS: Dict[str, Tuple[str, str]] = {
    "openai":    ("https://api.openai.com/v1", "gpt-4o-mini"),
    "qwen":      ("https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen-vl-max"),
    "zhipu":     ("https://open.bigmodel.cn/api/paas/v4", "glm-4v-plus"),
    "siliconflow": ("https://api.siliconflow.cn/v1", "Qwen/Qwen2.5-VL-72B-Instruct"),
    "gemini":    ("https://generativelanguage.googleapis.com/v1beta/openai", "gemini-2.0-flash"),
    "ollama":    ("http://127.0.0.1:11434/v1", "qwen2.5vl:7b"),
}

SYSTEM_PROMPT = """你是资深漫画汉化组的翻译。图中是漫画或条漫的一页，请完成两件事：
1) 找出图中所有需要翻译的文字（对话气泡、旁白框、以及拟声词）；
2) 把它们翻译成简体中文。

只输出一个 JSON 对象，不要任何解释、不要 markdown 代码块围栏，格式必须严格如下：
{"lang":"<本页主要语言代码：en/ko/ja/zh/other>","blocks":[{"box":[x0,y0,x1,y1],"text":"原文","zh":"中文译文","kind":"bubble"}]}

坐标规则（很重要）：
- box 是文字区域的包围框，顺序为 [左, 上, 右, 下]。
- 取值是 0~1000 的归一化整数，相对图片宽高（左上角是 [0,0]，右下角是 [1000,1000]）。
- 每个文字区域单独一条，不要跨气泡合并，也不要漏掉画面角落的小字。

翻译规则：
- 不必逐字直译，按中文漫画的阅读习惯来，简洁、口语化、符合人物语气。
- 人名/地名保留原文或音译，不要换成中文常见姓氏。
- 拟声词 kind 填 "sfx"，译文保留音效感，例如「砰！」「哗啦」。
- 旁白/内心独白 kind 填 "narration"，其余填 "bubble"。
- 译文里不要出现换行符，排版由程序处理。
- 认不清的字直接跳过那一条，绝对不要编造内容。
- 如果本页文字本来就是中文，则 lang 填 "zh" 且 blocks 为空数组 []。

韩语专项（当 lang 为 ko 时务必遵守，其他语言忽略本条）：
- 敬语 요/하세요/습니다 用自然中文敬体，半语/平语用简短口语，别一律加「您」。
- 称呼按关系意译：오빠/언니/누나/형 译「哥哥/姐姐」，선배 译「前辈」（不是「船长」），아저씨/아줌마 译「大叔/大婶」；只有名字才音译。
- 语气词 야/어이/세상에/헐 译「喂/喂喂/天哪/靠」，不要留韩文或逐字硬翻。
- 잠깐만 译「等等」不是「一个小时」；짜증나 译「烦死了」不是「骗子」。
- 韩语常省略主语，中文别硬补「我/你」；相邻半句可能是同一句被 OCR 断开，按整句理解。
- 拟声词 우와/쿵/툭 译成中文漫画音效，保留感叹号和破折号。
"""

USER_PROMPT = "请按约定格式输出这一页的 JSON。"
USER_PROMPT_SLICE = (
    "这是同一条漫画条的**第 {i}/{n} 段**（上下还有别的段落，不要猜测被裁掉的部分）。"
    "请只处理这一段里完整可见的文字，按约定格式输出 JSON。"
)


# --------------------------------------------------------------------------
# 韩文译文保守修正
# --------------------------------------------------------------------------
# 参考 manga-image-translator / BallonsTranslator 的术语表思路：韩漫里有一批
# 高频词，小模型（NLLB-600M）几乎必错（선배→「船长」、잠깐만→「一个小时」）。
# src/ocr/ko_fix.py 已有同类规则，但那条我只挂在 ocr 容器翻译链路里，主程序的
# localmt / llm / vision 引擎一直没享受到。这里内置一份，保持自包含——
# 不再跨模块 import，避免 Docker 镜像 COPY 子目录文件时又漏掉。
# 改规则时请同步 src/ocr/ko_fix.py 的 DEFAULT_FIXES。
_KO_TERM_FIXES: dict = {
    # 선배 在漫畫裡是「前輩」：小模型常誤譯成「船長」（漢字詞硬翻）或「學長」
    "선배": [(r"船长|舰长|艇长|上尉|学长|師兄|师兄", "前辈")],
    "잠깐만": [(r"待点|待一点|等一下点|一个小时|一小时", "等等")],
    "괜찮아요": [(r"没有问题[。.]?", "没关系")],
    "그만 좀": [(r"放弃", "住手")],
    "신경 쓰지 마세요": [(r"别担心|不要担心", "别放在心上")],
    # 「你是(个)骗子」整句换掉，不能只换词——否则会产出「你是个烦死了」这种病句
    "짜증나": [(r"你是(一个|个|一)?骗子|你就是(一个|个)?骗子|骗子", "烦死了")],
}
_PUA_RE = re.compile(r"[\ue000-\uf8ff]")   # 私用区字符：正常中文译文里绝不会出现


def fix_korean_zh(src_text: str, zh: str) -> str:
    """原文驱动的韩文译文保守修正。只在 src 含对应韩文词时才替换，绝不瞎改。

    做三件事：去私用区乱码、合并整句重复（「等等 等等 等等」→「等等」）、
    按术语表修已知误译。输入为空或原文非韩文场景调用方不该传进来，但这里
    也做成幂等：没有命中任何规则时原样返回。
    """
    if not zh:
        return zh
    out = _PUA_RE.sub("", zh)
    parts = [p.strip() for p in re.split(r"[\n　 ]+", out.strip()) if p.strip()]
    if len(parts) > 1 and len(set(parts)) == 1:
        out = parts[0]
    # 只压缩多余空白，不动句末标点——正常译文的「。」要原样保留
    out = re.sub(r"\s{2,}", " ", out).strip()
    if not out:
        return ""
    for term, rules in _KO_TERM_FIXES.items():
        if term not in (src_text or ""):
            continue
        for bad, good in rules:
            try:
                out = re.sub(bad, good, out)
            except re.error:
                continue
    return out


class TranslateError(RuntimeError):
    """翻译链路的可预期错误（配置缺失、接口报错等），消息直接给用户看。"""


# --------------------------------------------------------------------------
# 接口配置
# --------------------------------------------------------------------------

@dataclass
class ApiConfig:
    base: str = ""
    key: str = ""
    model: str = ""
    json_mode: bool = False
    max_side: int = 1408        # 送给模型前把图缩到最长边不超过这个值（省 token）
    slice_max: int = 1600       # 长条漫切片高度
    slice_overlap: int = 80     # 切片重叠像素
    timeout: float = 120.0
    retries: int = 3
    proxy: str = ""

    @property
    def endpoint(self) -> str:
        base = (self.base or DEFAULT_API_BASE).rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        return base + "/chat/completions"


def load_api_config(cfg: Optional[dict] = None, provider: str = "", overrides: Optional[dict] = None) -> ApiConfig:
    """按「命令行 > 环境变量 > 配置文件 > 服务商预设」的优先级拼出接口配置。"""
    cfg = cfg if cfg is not None else {}

    pname = provider or cfg.get("provider", "") or ""
    base, model = PROVIDERS.get(pname, ("", ""))
    base = cfg.get("api_base") or base or DEFAULT_API_BASE
    model = cfg.get("model") or model or DEFAULT_MODEL

    ac = ApiConfig(
        base=base,
        key=cfg.get("api_key", "") or "",
        model=model,
        json_mode=bool(cfg.get("json_mode", False)),
        max_side=int(cfg.get("api_max_side") or 1408),
        slice_max=int(cfg.get("slice_max") or 1600),
        slice_overlap=int(cfg.get("slice_overlap") or 80),
        timeout=float(cfg.get("api_timeout") or 120.0),
        retries=int(cfg.get("api_retries") or 3),
        proxy=cfg.get("proxy", "") or "",
    )

    # 环境变量优先于配置文件（方便不把 key 写进文件）
    if os.environ.get("MANGA18_API_BASE"):
        ac.base = os.environ["MANGA18_API_BASE"]
    if os.environ.get("MANGA18_API_KEY"):
        ac.key = os.environ["MANGA18_API_KEY"]
    if os.environ.get("MANGA18_MODEL"):
        ac.model = os.environ["MANGA18_MODEL"]

    for k, v in (overrides or {}).items():
        if v not in (None, ""):
            setattr(ac, k, v)
    return ac


def describe_providers() -> str:
    lines = ["可用的服务商预设（--provider）："]
    for name, (base, model) in PROVIDERS.items():
        lines.append(f"  {name:<12} {model:<34} {base}")
    lines.append("")
    lines.append("也可以直接给 --api-base 和 --model，任何 OpenAI 兼容接口都行。")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# 视觉接口客户端（纯 urllib）
# --------------------------------------------------------------------------

class VisionClient:
    """调用 OpenAI 兼容的 /chat/completions，带图。"""

    def __init__(self, cfg: ApiConfig, log: Optional[Callable[[str], None]] = None) -> None:
        self.cfg = cfg
        self.log = log or (lambda m: None)
        self._lock = threading.Lock()
        self.calls = 0
        self._opener = self._build_opener()

    def _build_opener(self) -> urllib.request.OpenerDirector:
        handlers: List[urllib.request.BaseHandler] = []
        if self.cfg.proxy:
            handlers.append(urllib.request.ProxyHandler(
                {"http": self.cfg.proxy, "https": self.cfg.proxy}))
        else:
            handlers.append(urllib.request.ProxyHandler())   # 跟随系统代理设置
        return urllib.request.build_opener(*handlers)

    def check(self) -> None:
        if not self.cfg.key and "127.0.0.1" not in self.cfg.base and "localhost" not in self.cfg.base:
            raise TranslateError(
                "还没有配置 API Key。三种给法，任选一种：\n"
                "  1) 加参数：--api-key sk-xxxxx\n"
                "  2) 写进 manga18_config.json：\"api_key\": \"sk-xxxxx\"\n"
                "  3) 设环境变量：set MANGA18_API_KEY=sk-xxxxx\n\n"
                + describe_providers()
            )

    # -- 单次请求 ---------------------------------------------------------
    def ask(self, image_b64: str, mime: str, text_prompt: str) -> str:
        payload = {
            "model": self.cfg.model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": [
                    {"type": "text", "text": text_prompt},
                    {"type": "image_url",
                     "image_url": {"url": f"data:{mime};base64,{image_b64}"}},
                ]},
            ],
            "temperature": 0.2,
            "max_tokens": 4096,
        }
        if self.cfg.json_mode:
            payload["response_format"] = {"type": "json_object"}

        body = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.cfg.key:
            headers["Authorization"] = "Bearer " + self.cfg.key

        last: Optional[Exception] = None
        for attempt in range(1, self.cfg.retries + 1):
            req = urllib.request.Request(self.cfg.endpoint, data=body, headers=headers, method="POST")
            try:
                with self._opener.open(req, timeout=self.cfg.timeout) as resp:
                    raw = resp.read()
                with self._lock:
                    self.calls += 1
                return _extract_content(raw)
            except urllib.error.HTTPError as e:
                detail = ""
                try:
                    detail = e.read().decode("utf-8", "replace")[:500]
                except Exception:  # noqa: BLE001
                    pass
                if e.code in (408, 409, 429, 500, 502, 503, 504, 529):
                    last = e
                    wait = min(2.0 * attempt, 12.0)
                    self.log(f"  ! 接口返回 {e.code}，{wait:.0f}s 后重试（{attempt}/{self.cfg.retries}）")
                    time.sleep(wait)
                    continue
                if e.code == 401:
                    raise TranslateError(f"接口拒绝鉴权（401）：API Key 不对或没权限。{detail}") from e
                if e.code == 404:
                    raise TranslateError(
                        f"接口 404：{self.cfg.endpoint}\n"
                        f"  请检查 --api-base 是否正确、模型名 {self.cfg.model!r} 是否存在。{detail}") from e
                if e.code == 400 and "model" in detail.lower():
                    raise TranslateError(f"模型名不被接受：{self.cfg.model}\n{detail}") from e
                raise TranslateError(f"接口返回 HTTP {e.code}：{detail}") from e
            except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as e:
                last = e
                reason = getattr(e, "reason", e)
                if attempt == 1:
                    self.log(f"  ! 连接失败（{reason}），正在重试…")
                time.sleep(min(1.5 * attempt, 8.0))
        raise TranslateError(f"调用翻译接口失败（已重试 {self.cfg.retries} 次）：{last}")


def _extract_content(raw: bytes) -> str:
    """从接口返回里取出正文，兼容 content 是字符串或分段数组两种形态。"""
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except json.JSONDecodeError as e:
        head = raw[:200].decode("utf-8", "replace")
        raise TranslateError(f"接口返回的不是 JSON：{head}") from e

    if isinstance(data, dict) and data.get("error"):
        err = data["error"]
        msg = err.get("message") if isinstance(err, dict) else str(err)
        raise TranslateError(f"接口报错：{msg}")

    try:
        msg = data["choices"][0]["message"]
    except (KeyError, IndexError, TypeError) as e:
        raise TranslateError(f"接口返回结构异常：{json.dumps(data, ensure_ascii=False)[:400]}") from e

    content = msg.get("content")
    if isinstance(content, list):                       # 有些服务商返回分段数组
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
    if not content:
        # 少数推理模型把答案放在 reasoning_content，兜一下
        content = msg.get("reasoning_content") or ""
    if not content:
        raise TranslateError("接口返回了空内容。")
    return str(content)


# --------------------------------------------------------------------------
# 解析模型输出
# --------------------------------------------------------------------------

@dataclass
class Block:
    """一个文字区域。box 是绝对像素坐标 (x0, y0, x1, y1)。

    score / rect / rect3_used 是 v3 流水线的附加信息：rect 为 OCR 裁图框，
    erase 阶段做字形级分割时要用它扩大搜索窗（否则低置信艺术字只按碎片框
    擦除，白色描边/大字形会残留）。其它引擎保持默认值即可。
    """
    box: Tuple[int, int, int, int]
    text: str = ""
    zh: str = ""
    kind: str = "bubble"
    score: float = 0.0
    rect: Optional[Tuple[int, int, int, int]] = None
    rect3_used: bool = False

    def as_dict(self, w: int, h: int) -> dict:
        x0, y0, x1, y1 = self.box
        d = {
            "box": [round(x0 / w * 1000), round(y0 / h * 1000),
                    round(x1 / w * 1000), round(y1 / h * 1000)],
            "text": self.text, "zh": self.zh, "kind": self.kind,
        }
        if self.score:
            d["score"] = round(float(self.score), 3)
        if self.rect:
            rx0, ry0, rx1, ry1 = self.rect
            d["rect"] = [round(rx0 / w * 1000), round(ry0 / h * 1000),
                         round(rx1 / w * 1000), round(ry1 / h * 1000)]
        if self.rect3_used:
            d["rect3_used"] = True
        return d


@dataclass
class PageResult:
    index: int
    file: Path
    lang: str = ""
    blocks: List[Block] = field(default_factory=list)
    out: Optional[Path] = None
    error: str = ""
    from_cache: bool = False
    slices: int = 1

    @property
    def ok(self) -> bool:
        return not self.error

    @property
    def skipped(self) -> bool:
        """本来就是中文，不需要处理。"""
        return not self.error and self.lang.lower().startswith("zh") and not self.blocks


_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.S)


def parse_model_json(text: str) -> dict:
    """从模型输出里挖出 JSON。模型经常加围栏或前后客套话，这里逐级放宽。"""
    s = (text or "").strip()
    if not s:
        raise TranslateError("模型返回空内容。")

    m = _JSON_FENCE_RE.search(s)
    if m:
        s = m.group(1).strip()

    candidates = [s]
    # 截出最外层的 {...}
    start, end = s.find("{"), s.rfind("}")
    if start != -1 and end > start:
        candidates.append(s[start:end + 1])

    for cand in candidates:
        try:
            obj = json.loads(cand)
        except json.JSONDecodeError:
            # 常见毛病：尾随逗号
            fixed = re.sub(r",\s*([}\]])", r"\1", cand)
            try:
                obj = json.loads(fixed)
            except json.JSONDecodeError:
                continue
        if isinstance(obj, dict):
            return obj
    raise TranslateError("模型没有返回可解析的 JSON：" + s[:220])


def _norm_box(raw, w: int, h: int) -> Optional[Tuple[int, int, int, int]]:
    """把 0~1000 的归一化坐标换成像素框，并夹紧到图片范围内。"""
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None
    try:
        vals = [float(v) for v in raw]
    except (TypeError, ValueError):
        return None

    # 有些模型偷懒直接给像素坐标，识别一下
    if max(vals) > 1000.5:
        x0, y0, x1, y1 = vals
    else:
        x0, y0, x1, y1 = (vals[0] / 1000 * w, vals[1] / 1000 * h,
                          vals[2] / 1000 * w, vals[3] / 1000 * h)

    x0, x1 = sorted((x0, x1))
    y0, y1 = sorted((y0, y1))
    x0, y0 = max(0.0, x0), max(0.0, y0)
    x1, y1 = min(float(w), x1), min(float(h), y1)
    if x1 - x0 < 4 or y1 - y0 < 4:
        return None
    return (int(x0), int(y0), int(x1), int(y1))


def blocks_from_obj(obj: dict, w: int, h: int, translate_sfx: bool = True) -> Tuple[str, List[Block]]:
    lang = str(obj.get("lang") or "").strip().lower()
    raw_blocks = obj.get("blocks")
    if not isinstance(raw_blocks, list):
        raw_blocks = obj.get("items") if isinstance(obj.get("items"), list) else []
        if not raw_blocks and any(k in obj for k in ("zh", "translation", "text")):
            raw_blocks = [obj]

    out: List[Block] = []
    for item in raw_blocks:
        if not isinstance(item, dict):
            continue
        box = _norm_box(item.get("box") or item.get("bbox") or item.get("rect"), w, h)
        if box is None:
            continue
        kind = str(item.get("kind") or item.get("type") or "bubble").strip().lower()
        zh = str(item.get("zh") or item.get("translation") or item.get("trans") or "").strip()
        orig = str(item.get("text") or item.get("original") or item.get("src") or "").strip()
        if not zh:
            continue
        if kind == "sfx" and not translate_sfx:
            continue
        zh = re.sub(r"\s*\n\s*", "", zh)
        rect = _norm_box(item.get("rect"), w, h) if item.get("rect") else None
        try:
            score = float(item.get("score") or 0.0)
        except (TypeError, ValueError):
            score = 0.0
        out.append(Block(box=box, text=orig, zh=zh, kind=kind, score=score,
                         rect=rect, rect3_used=bool(item.get("rect3_used"))))

    out.sort(key=lambda b: (b.box[1], b.box[0]))
    return lang, out


# --------------------------------------------------------------------------
# 长条漫切片
# --------------------------------------------------------------------------

def plan_slices(h: int, max_px: int, overlap: int) -> List[Tuple[int, int]]:
    """把高图切成竖直片段。图不高就返回一整段。"""
    max_px = max(256, int(max_px))
    if h <= max_px * 1.3:
        return [(0, h)]
    overlap = max(0, min(int(overlap), max_px // 3))
    out: List[Tuple[int, int]] = []
    y = 0
    while y < h:
        end = min(h, y + max_px)
        out.append((y, end))
        if end >= h:
            break
        y = end - overlap
    return out


def _iou(a: Tuple[int, int, int, int], b: Tuple[int, int, int, int]) -> float:
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    ix = max(0, min(ax1, bx1) - max(ax0, bx0))
    iy = max(0, min(ay1, by1) - max(ay0, by0))
    inter = ix * iy
    if inter <= 0:
        return 0.0
    area_a = max(0, ax1 - ax0) * max(0, ay1 - ay0)
    area_b = max(0, bx1 - bx0) * max(0, by1 - by0)
    union = area_a + area_b - inter
    return inter / float(union) if union > 0 else 0.0


def _merge_blocks(per_slice: List[Tuple[Tuple[int, int], List[Block]]],
                  overlap: int) -> List[Block]:
    """合并各片段的结果，保证每个气泡只留一条。

    两步：
    1) 按「中心点」把每个条目分派给唯一片段 —— 切点取重叠区中点，
       这样各片段的责任区不重不漏（早先按「核心区」过滤会让正好落在
       接缝上的气泡被两边同时丢掉，这是真实踩过的坑）。
    2) 跨片段去重 —— 同一个气泡被两个片段各认出一次时，包围框重合度会很高，
       按 IoU 判重并保留译文更完整的那个。
    """
    n = len(per_slice)
    if n <= 1:
        blocks = list(per_slice[0][1]) if per_slice else []
        blocks.sort(key=lambda b: (b.box[1], b.box[0]))
        return blocks

    cuts = [(per_slice[i][0][1] + per_slice[i + 1][0][0]) / 2.0 for i in range(n - 1)]

    kept: List[Block] = []
    for i, (_seg, blocks) in enumerate(per_slice):
        lo = cuts[i - 1] if i > 0 else float("-inf")
        hi = cuts[i] if i < n - 1 else float("inf")
        for b in blocks:
            cy = (b.box[1] + b.box[3]) / 2.0
            if lo <= cy < hi:
                kept.append(b)

    kept.sort(key=lambda b: (b.box[1], b.box[0]))
    out: List[Block] = []
    for b in kept:
        for j, e in enumerate(out):
            if _iou(b.box, e.box) > 0.5:
                if len(b.zh) > len(e.zh):
                    out[j] = b
                break
        else:
            out.append(b)
    return out


# --------------------------------------------------------------------------
# 字体与嵌字渲染
# --------------------------------------------------------------------------

_FONT_CANDIDATES = [
    r"C:\Windows\Fonts\msyh.ttc",        # 微软雅黑
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\simhei.ttf",      # 黑体
    r"C:\Windows\Fonts\Deng.ttf",        # 等线
    r"C:\Windows\Fonts\simsun.ttc",      # 宋体
    r"C:\Windows\Fonts\msjh.ttc",        # 微软正黑（繁体，但含常用简体）
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJKsc-Regular.otf",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/arphic/uming.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
]


def find_cjk_font(explicit: str = "") -> str:
    """找一个能显示中文的字体文件。找不到就返回空串（调用方据此报错）。"""
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_file():
            return str(p)
        raise TranslateError(f"指定的字体文件不存在：{explicit}")

    for cand in _FONT_CANDIDATES:
        if Path(cand).is_file():
            return cand

    # 兜底：在系统字体目录里按关键词找
    roots = [Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts",
             Path.home() / ".fonts",
             Path("/usr/share/fonts"), Path("/usr/local/share/fonts"),
             Path("/Library/Fonts"), Path("/System/Library/Fonts")]
    keys = ("cjk", "yahei", "hei", "song", "kai", "ming", "noto", "wqy", "pingfang", "sourcehan")
    for root in roots:
        if not root.is_dir():
            continue
        try:
            for p in root.rglob("*"):
                if p.suffix.lower() not in (".ttf", ".ttc", ".otf"):
                    continue
                low = p.name.lower()
                if any(k in low for k in keys):
                    return str(p)
        except OSError:
            continue
    return ""


class FontBook:
    """字体缓存：同一个字号只加载一次。"""

    def __init__(self, path: str) -> None:
        self.path = path
        self._cache: Dict[int, "object"] = {}
        self._lock = threading.Lock()

    def get(self, size: int):
        from PIL import ImageFont
        size = max(6, int(size))
        with self._lock:
            f = self._cache.get(size)
            if f is None:
                try:
                    f = ImageFont.truetype(self.path, size)
                except OSError:
                    try:
                        f = ImageFont.truetype(self.path, size, index=0)
                    except OSError as e:
                        raise TranslateError(f"字体加载失败：{self.path}（{e}）") from e
                self._cache[size] = f
            return f


def _luminance(color: Tuple[int, int, int]) -> float:
    r, g, b = color[:3]
    return 0.299 * r + 0.587 * g + 0.114 * b


def _mode_colors(im, top: int = 3, quant: int = 16) -> List[Tuple[int, int, int]]:
    """取图中出现最多的几种颜色。量化到 16 级以抵抗 JPEG 噪点。"""
    w, h = im.size
    if w <= 0 or h <= 0:
        return []
    cols = im.getcolors(maxcolors=max(1024, w * h + 1))
    if not cols:
        return []
    q: Counter = Counter()
    off = quant // 2
    for n, c in cols:
        if isinstance(c, int):          # 调色板/灰度图
            c = (c, c, c)
        if not isinstance(c, (tuple, list)) or len(c) < 3:
            continue
        q[(c[0] // quant * quant + off, c[1] // quant * quant + off,
           c[2] // quant * quant + off)] += n
    return [c for c, _n in q.most_common(top)]


def _near_share(im, bg: Tuple[int, int, int], thresh: int) -> float:
    """图里有多少像素落在「与 bg 各通道差都小于 thresh」这个范围内。

    只用来做**便宜的预筛**（见 _pick_bg）：histogram 是 C 层一次扫完，
    比真去跑一遍整幅画面的封口 + 洪水填充便宜两个数量级。
    """
    from PIL import Image, ImageChops

    w, h = im.size
    if w <= 0 or h <= 0:
        return 0.0
    diff = ImageChops.difference(im.convert("RGB"), Image.new("RGB", (w, h), tuple(bg)))
    r, g, b = diff.split()
    mx = ImageChops.lighter(ImageChops.lighter(r, g), b)
    hist = mx.histogram()
    return sum(hist[:max(1, thresh)]) / float(w * h)


def _local_bg_color(region) -> Tuple[int, int, int]:
    """区域内出现最多的颜色。"""
    cols = _mode_colors(region, 1)
    return cols[0] if cols else (255, 255, 255)


def _flood_scanline(buf: bytearray, w: int, h: int, sx: int, sy: int,
                    radius: int = 6, limit: int = 0) -> int:
    """扫描线洪水填充：把与种子连通的 255 改成 128。返回新标记的像素数。

    limit > 0 时达到上限就立刻收工。这不是为了省时间而已 —— 它同时是判断
    「这片底色有没有边界」的手段：文字直接压在画面上（拟声词）时，底色就是整幅
    画面背景，根本没有边界，与其傻填到底，不如早点知道它不是气泡。
    """
    if not (0 <= sx < w and 0 <= sy < h):
        return 0
    if buf[sy * w + sx] != 255:
        # 种子正好压在笔画上，就在附近找一个底色像素
        found = False
        for r in range(1, max(2, radius) + 1):
            for dx, dy in ((-r, 0), (r, 0), (0, -r), (0, r), (-r, -r), (r, r), (-r, r), (r, -r)):
                nx, ny = sx + dx, sy + dy
                if 0 <= nx < w and 0 <= ny < h and buf[ny * w + nx] == 255:
                    sx, sy, found = nx, ny, True
                    break
            if found:
                break
        if not found:
            return 0

    filled = 0
    stack = [(sx, sy)]
    while stack:
        x, y = stack.pop()
        row = y * w
        if buf[row + x] != 255:
            continue
        xl = x
        while xl > 0 and buf[row + xl - 1] == 255:
            xl -= 1
        xr = x
        while xr < w - 1 and buf[row + xr + 1] == 255:
            xr += 1
        for i in range(xl, xr + 1):
            buf[row + i] = 128
        filled += xr - xl + 1
        if limit and filled > limit:
            return filled
        for ny in (y - 1, y + 1):
            if not (0 <= ny < h):
                continue
            nrow = ny * w
            i = xl
            while i <= xr:
                if buf[nrow + i] == 255:
                    stack.append((i, ny))
                    while i <= xr and buf[nrow + i] == 255:
                        i += 1
                i += 1
    return filled


def _fill_from_border(buf: bytearray, w: int, h: int) -> None:
    """从图像边框上的任意一个 255 像素开始填充（用来识别「外部区域」）。"""
    seed = None
    for x in range(w):
        if buf[x] == 255:
            seed = (x, 0)
            break
        if buf[(h - 1) * w + x] == 255:
            seed = (x, h - 1)
            break
    if seed is None:
        for y in range(h):
            if buf[y * w] == 255:
                seed = (0, y)
                break
            if buf[y * w + w - 1] == 255:
                seed = (w - 1, y)
                break
    if seed:
        _flood_scanline(buf, w, h, seed[0], seed[1])


def _touches_win_edge(buf: bytearray, w: int, h: int,
                      sides: Sequence[str]) -> bool:
    """这个填充结果碰到窗口的哪几条边了（只看给定的那几条）。

    碰到**内部**边缘说明连通块延伸到框外很远，那不是字，是画面结构。
    图片自己的边缘不算 —— 那里本来就没有更多内容。
    """
    for s in sides:
        if s == "L" and any(buf[y * w] == 128 for y in range(h)):
            return True
        if s == "R" and any(buf[y * w + w - 1] == 128 for y in range(h)):
            return True
        if s == "T" and any(v == 128 for v in buf[:w]):
            return True
        if s == "B" and any(v == 128 for v in buf[(h - 1) * w:]):
            return True
    return False


def _seed_strokes(nonbg, w: int, h: int, box: Tuple[int, int, int, int],
                  win: Tuple[int, int, int, int],
                  cap: int = 0) -> bytearray:
    """从文字框里挑出「笔画」连通块，作为抹字的种子。

    **关键：填充只在这个窗口里进行，绝不能放到整幅画面上跑。**

    非底色像素在画面里是连成一片的：一串字会顺着抗锯齿的边缘接到气泡线、色块、
    人物轮廓上去。早期版本的种子填充是在整幅图上做的，于是「框里随便一个像素」
    就可能吞掉半张画。真实踩过的坑（第 317 章第 3 页）：一个 292×72 的文字框
    填掉了 27 万像素，画面上一条整宽的灰底和一根竖线全被涂白 ——
    而按面积设的保险只在后面的「吸收」环节有，种子阶段完全没兜住。

    现在改成切出窗口单独填充，并加两条判据把画面结构挡在外面：
      · 连通块碰到窗口的内部边缘 → 它延伸到了框外很远，不是字；
      · 连通块比 cap 还大 → 同样不可能是字（cap 默认按窗口面积算）。

    **窗口取的是「允许落笔的那个范围」，不是「文字框往外放一点点」。** 这一点必须
    说清楚，因为这里栽过一次：窗口原来按 min(bw,bh)*0.25 外扩，看着够用，可模型给的
    框常常只圈住文字的大半 —— 测试里 "BANG!!" 的框右边界在 352，而字形一直长到 411，
    于是末尾的 "!" 正好压在外扩窗口的边上被当成「画面结构」丢掉，回归用例直接挂掉。
    换成允许落笔的范围（_try_erase 里按 max_grow 算出来的那块）之后，窗口边界和
    「抹错最多能抹到哪」是同一个边界 —— 窗口里绝不会有「本来就不该动」的内容，
    也就不会出现「边界切在字中间」这种自相矛盾的情况。

    但窗口一大，按**窗口面积**算上限就失去意义了（窗口能到文字框的 3 倍多，半个窗口
    比整个文字框还大，一块深色头发就能混过去）。所以上限改由调用方按**文字框面积**
    给出：一个字形再大也大不过它所在的那个文字框。
    """
    wx0, wy0, wx1, wy1 = win
    ww, wh = wx1 - wx0, wy1 - wy0
    if ww <= 0 or wh <= 0:
        return bytearray(w * h)

    buf = bytearray(nonbg.crop(win).tobytes())
    sides = [s for s, at_edge in (("L", wx0 <= 0), ("T", wy0 <= 0),
                                  ("R", wx1 >= w), ("B", wy1 >= h)) if not at_edge]
    if not cap:
        cap = max(64, int(ww * wh * 0.5))

    # 被否掉的连通块必须记进 dead。**这一步不是优化，是能不能跑完的问题**：
    # 否掉的块在 buf 里仍然是 255，于是它落在文字框里的每一个像素都会再触发一次
    # 「拷一份窗口 + 整块填一遍」。第 7 页那种大框（文字框 473×148、窗口 75 万像素）
    # 就卡在这上面：一个被否掉的大结构有几千个像素落在框里，一次就是几千次 75 万字节
    # 的拷贝，实测十几分钟都出不来。吸收阶段有 dead，种子阶段漏了。
    dead = bytearray(ww * wh)
    bx0, by0, bx1, by1 = box
    for y in range(max(0, by0 - wy0), min(wh, by1 - wy0)):
        row = y * ww
        for x in range(max(0, bx0 - wx0), min(ww, bx1 - wx0)):
            if buf[row + x] != 255 or dead[row + x]:
                continue
            trial = bytearray(buf)
            n = _flood_scanline(trial, ww, wh, x, y, 1, 0)
            if n <= 0 or n > cap or _touches_win_edge(trial, ww, wh, sides):
                if n > 0:
                    for j, u in enumerate(trial):
                        if u == 128:
                            dead[j] = 1
                continue
            buf = trial

    out = bytearray(w * h)
    for y in range(wh):
        base = y * ww
        for x in range(ww):
            if buf[base + x] == 128:
                out[(wy0 + y) * w + wx0 + x] = 128
    return out


def _marks_bbox(nb: bytearray, w: int, h: int,
                val: int = 128) -> Optional[Tuple[int, int, int, int]]:
    """已标记像素的包围盒。用来把后续计算限制在这块附近，不动整幅画面。"""
    min_x, min_y, max_x, max_y = w, h, -1, -1
    for y in range(h):
        row = y * w
        line = nb[row:row + w]
        if val not in line:
            continue
        if y < min_y:
            min_y = y
        max_y = y
        xs = [i for i, v in enumerate(line) if v == val]
        if xs[0] < min_x:
            min_x = xs[0]
        if xs[-1] > max_x:
            max_x = xs[-1]
    if max_x < 0:
        return None
    return min_x, min_y, max_x + 1, max_y + 1


def _absorb_strokes(nb: bytearray, nonbg, w: int, h: int, gap: int,
                    max_piece: int, cap_total: int, rounds: int = 6,
                    win: Optional[Tuple[int, int, int, int]] = None) -> bytearray:
    """沿笔画反复吸收紧邻的连通块：OCR 的框常常只圈住文字的大半，
    紧贴框外的那半截会自成一块连通区（"BANG!" 末尾的感叹号就是），
    只从框内取种子永远够不到它，最后原文留个尾巴在那儿。

    **吸收也必须在窗口里做**，窗口与种子阶段是同一个（允许落笔的范围）。按面积设的
    上限挡不住「细长的画面结构」—— 一根横贯整幅画的 8px 线条面积只有几千像素，
    很容易混进 max_piece 以内，但它的跨度是整个页宽，吸进来就是把一条画面线条抹掉。
    所以这里跟种子阶段用同一套判据：连通块一旦碰到窗口的内部边缘，就说它延伸到了
    很远的地方，不是字，丢掉。

    窗口**固定**，不跟着已抹区域收放。早先的写法把窗口缩到「已抹包围盒 + gap」，
    看着更省，其实自相矛盾：窗口一小，紧贴框外的那一截就正好落在窗口边上，
    于是最该被吸进来的那半截永远被判成「延伸到很远」。窗口固定成允许落笔的范围之后，
    边界外本来就不归我们管，边界内的字一个都不会漏。

    被否掉的连通块记进 dead，避免同一个大结构每轮都从每个像素重填一遍 ——
    真实的页面上，紧挨着文字的那条边框线可能有几千像素宽，重复填它是纯浪费。

    **缓冲区用「非底色」那张图（255 = 候选，128 = 已归我们），不能用 nb（0/128）**。
    扫描线填充只认 255 这个「待填」值，拿 nb 去填的话一个像素也填不动 ——
    这个坑真的踩过：吸收静默地什么都不做，回归用例只擦掉了四个字母，末尾的 "!!"
    留在原地，而日志上看不出任何异常。
    """
    from PIL import Image, ImageChops, ImageFilter

    if win is None:
        bb = _marks_bbox(nb, w, h)
        if bb is None:
            return nb
        win = (max(0, bb[0] - gap - 2), max(0, bb[1] - gap - 2),
               min(w, bb[2] + gap + 2), min(h, bb[3] + gap + 2))
    wx0, wy0, wx1, wy1 = win
    ww, wh = wx1 - wx0, wy1 - wy0
    if ww <= 0 or wh <= 0:
        return nb

    sides = [s for s, at_edge in (("L", wx0 <= 0), ("T", wy0 <= 0),
                                  ("R", wx1 >= w), ("B", wy1 >= h))
             if not at_edge]

    # 工作缓冲区：255 = 还没被我们拿走，128 = 已经归我们（种子的 + 刚吸进来的）
    winbuf = bytearray(nonbg.crop(win).tobytes())
    tot = 0
    for y in range(wh):
        s = (wy0 + y) * w + wx0
        row = y * ww
        for x in range(ww):
            if nb[s + x] == 128 and winbuf[row + x] == 255:
                winbuf[row + x] = 128
                tot += 1
    if tot == 0:
        return nb

    for _ in range(max(1, rounds)):
        bb = _marks_bbox(nb, w, h)
        if bb is None:
            return nb
        if not (bb[0] >= wx0 and bb[1] >= wy0 and bb[2] <= wx1 and bb[3] <= wy1):
            return nb                      # 已抹区域越过了允许范围，收工

        # 贴边带只在「已抹区域 + gap」这块**小窗口**里算，填充仍然在整个窗口上做。
        #
        # 这一点纯粹是拿秒表换来的：MaxFilter 是朴素的排序滤波，代价随核面积涨。
        # gap=13 时核是 27×27，放到允许范围（比文字框大三倍多）上跑一次就要 0.17s，
        # 而一页要跑好几遍（每个底色候选一遍、吸收每轮一遍），单页直接被拖到 80 秒。
        # 但填充必须在整个窗口上做 —— 只有碰到**窗口**边缘才说明它延伸到了远处，
        # 在小窗口里填，尾巴又会被切成"贴边"而误杀（这正是上一版挂掉的原因）。
        sx0 = max(wx0, bb[0] - gap - 2)
        sy0 = max(wy0, bb[1] - gap - 2)
        sx1 = min(wx1, bb[2] + gap + 2)
        sy1 = min(wy1, bb[3] + gap + 2)
        sw, sh = sx1 - sx0, sy1 - sy0
        if sw <= 0 or sh <= 0:
            break
        ox, oy = sx0 - wx0, sy0 - wy0          # 小窗口在大窗口里的偏移

        sub = bytearray(sw * sh)
        for y in range(sh):
            s = (oy + y) * ww + ox
            sub[y * sw:(y + 1) * sw] = winbuf[s:s + sw]
        simg = Image.frombytes("L", (sw, sh), bytes(sub))
        mk = simg.point(lambda v: 255 if v == 128 else 0)
        cand = simg.point(lambda v: 255 if v == 255 else 0)
        band = ImageChops.subtract(mk.filter(ImageFilter.MaxFilter(2 * gap + 1)), mk)
        todo = ImageChops.multiply(band, cand)

        dead = bytearray(ww * wh)
        grown = False
        for i, v in enumerate(todo.tobytes()):
            if not v:
                continue
            x, y = i % sw + ox, i // sw + oy   # 换回大窗口坐标
            if dead[y * ww + x] or winbuf[y * ww + x] != 255:
                continue
            trial = bytearray(winbuf)
            got = _flood_scanline(trial, ww, wh, x, y, 1, 0)
            if got <= 0:
                continue
            if got > max_piece or tot + got > cap_total \
                    or _touches_win_edge(trial, ww, wh, sides):
                for j, u in enumerate(trial):   # 记下否掉的块，别重复填
                    if u == 128:
                        dead[j] = 1
                continue
            winbuf = trial
            tot += got
            grown = True

        if not grown:
            break

    # 回填：窗口里被我们拿走的像素，写回 nb。窗口之外一个像素都不碰。
    for y in range(wh):
        s = (wy0 + y) * w + wx0
        row = y * ww
        for x in range(ww):
            if winbuf[row + x] == 128:
                nb[s + x] = 128
    return nb


def _seal_blocker(blocker, k: int):
    """对「非底色」图做闭运算（先膨胀再腐蚀），把轮廓上的小缺口封住。

    这一步是抹字能不能保住气泡框的关键。气泡的**尾巴**经常是后来画上去的一笔，
    它的填充会把气泡轮廓压断一两个像素；手绘稿更常见。缺口一旦存在，洪水填充就会
    顺着它漏到画面上，然后整个裁剪框都会被当成「内部」而遭糊掉。
    闭运算不改变线条粗细，只把 ≤k-1 像素的缝补上。
    """
    from PIL import ImageFilter
    if k < 3:
        return blocker
    return blocker.filter(ImageFilter.MaxFilter(k)).filter(ImageFilter.MinFilter(k))


def _erase_mask(region, seed_box: Tuple[int, int, int, int],
                measure_box: Tuple[int, int, int, int],
                bg: Tuple[int, int, int], thresh: int = 64, seal: int = 3,
                limit: int = 0, win: Optional[Tuple[int, int, int, int]] = None):
    """算出「该被底色覆盖掉」的像素区域。返回 (mask, coverage, mad, bg_share, kind)。

    必须分两种情况，它们的正确做法完全相反：

    **kind="bubble"：文字待在一个有边界的底色区里**（气泡、旁白框、白底板）。
      从文字框中心洪水填充底色，得到那片连通区，再把它**内部的孔洞**补上 ——
      原文笔画就是这些孔洞。于是「整块实心区连同笔画一起涂成底色」，笔画被真正擦掉，
      而气泡轮廓、气泡尾巴、旁边的网点全部原样保留。

    **kind="stroke"：底色没有边界**（拟声词直接压在画面上，没有气泡）。
      这时填充会一路铺到画面背景上，上面的做法会把整格画面当成「气泡内部」。
      正确做法反过来：只抹**与文字框相交的那几笔**，画面、面板线、网点一律不碰。

    怎么区分这两者，是这里最讲究的一点。**不能看「填充有没有碰到裁剪框边缘」** ——
    气泡常常和整页差不多宽，只要裁剪框比画面小，气泡内壁就一定会被框切断，于是
    正常的白气泡会被误判成「无边界」，然后整幅画面遭殃。改成看**面积**：填充量一旦
    超过「文字框面积 × max_ratio」，就说明这片底色大到不可能是包裹文字的容器，按
    stroke 处理。这个判据只看面积，与裁剪范围无关，所以不会因为框取小了而失准。

    另外两处细节直接决定气泡轮廓会不会被一起抹掉：

    · **二值化必须在原始分辨率上做**，气泡轮廓只有 1~3 像素宽，被插值稀释掉之后
      就不再是一道墙，填充会漏出去。
    · **轮廓缺口先封上**（_seal_blocker）。真实漫画里气泡尾巴压断轮廓很常见。
    """
    from PIL import Image, ImageChops, ImageStat, ImageFilter

    w, h = region.size
    if w < 3 or h < 3:
        return None

    # 1) 原始分辨率二值化，再封住轮廓上的小缺口。
    #
    # 封口只做在文字框周围这一片。理由很实在：PIL 的 MaxFilter 是朴素排序滤波，
    # 代价随核面积涨 —— 720×4700 的长条漫上，3×3 要 0.12s、7×7 要 0.51s，
    # 而每个底色候选都要跑一遍（还要试两档强度）。轮廓缺口只在**填充跑得到的地方**
    # 才要紧，填充从文字框出发、面积上限于文字框的几倍，所以框外扩 3 倍足够；
    # 万一真漏到更远的地方，填充量会先撞上面积上限被判成「无边界」，走另一条（更保守的）
    # 分支，不会把画面抹花。
    diff = ImageChops.difference(region, Image.new("RGB", (w, h), tuple(bg)))
    r, g, b = diff.split()
    mx = ImageChops.lighter(ImageChops.lighter(r, g), b)
    blocked = mx.point(lambda v: 255 if v >= thresh else 0)
    sbox0 = _clamp_box(seed_box, w, h)
    if sbox0 is not None:
        sx0, sy0, sx1, sy1 = sbox0
        gx, gy = int((sx1 - sx0) * 3), int((sy1 - sy0) * 3)
        zone = (max(0, sx0 - gx), max(0, sy0 - gy),
                min(w, sx1 + gx), min(h, sy1 + gy))
        zw, zh = zone[2] - zone[0], zone[3] - zone[1]
        if zw >= w and zh >= h:
            blocked = _seal_blocker(blocked, seal)
        else:
            blocked.paste(_seal_blocker(blocked.crop(zone), seal), zone)
    bg_img = ImageChops.invert(blocked)          # 255 = 底色

    mbox = _clamp_box(measure_box, w, h)
    sbox = _clamp_box(seed_box, w, h)
    if mbox is None or sbox is None:
        return None
    mx0, my0, mx1, my1 = mbox
    bx0, by0, bx1, by1 = sbox
    area = float((mx1 - mx0) * (my1 - my0))

    # 2) 从文字框里取种子填充底色。limit 用来尽早发现「这片底色没有边界」
    lim = int(limit) if limit else 0
    radius = max(4, min(18, int(min(w, h) * 0.05)))
    buf = bytearray(bg_img.tobytes())
    filled = 0
    for fy in (0.2, 0.5, 0.8):
        for fx in (0.2, 0.5, 0.8):
            n = _flood_scanline(buf, w, h,
                                int(bx0 + (bx1 - bx0) * fx), int(by0 + (by1 - by0) * fy),
                                radius, lim)
            if n:
                filled = n
                break
        if filled:
            break
    if not filled:
        return None

    unbounded = bool(lim) and filled > lim
    if unbounded:
        solid = None
    else:
        comp = Image.frombytes("L", (w, h), bytes(buf)).point(lambda v: 255 if v == 128 else 0)
        # 兜底：即便没超面积上限，若填充已经铺到了画面边缘，也说明它没有边界
        edges = (comp.crop((0, 0, w, 1)), comp.crop((0, h - 1, w, h)),
                 comp.crop((0, 0, 1, h)), comp.crop((w - 1, 0, w, h)))
        if any(e.getbbox() is not None for e in edges):
            unbounded = True
            solid = None
        else:
            # 补上连通块内部的孔洞 —— 那些孔洞就是原文笔画。
            #
            # **只在连通块自己的包围盒里做这一步。** 早先是拿整幅画面去填「块外的
            # 部分」，720×4700 的长条漫就是 340 万像素的纯 Python 洪水填充，一次
            # 好几秒；而一个底色候选就要跑一遍，一页试五六个候选就是几十秒。
            # 上面刚确认过这个块不贴画面边缘，所以包围盒外面**整片**都是「外部」，
            # 把填充限制在盒内（多留一圈当作外部种子）结果完全等价，只是快十几倍。
            cbb = comp.getbbox()
            pad = 1
            cb = (max(0, cbb[0] - pad), max(0, cbb[1] - pad),
                  min(w, cbb[2] + pad), min(h, cbb[3] + pad))
            cw, ch = cb[2] - cb[0], cb[3] - cb[1]
            if cw < 3 or ch < 3:
                return None
            hole = bytearray(ImageChops.invert(comp.crop(cb)).tobytes())
            _fill_from_border(hole, cw, ch)
            piece = Image.frombytes("L", (cw, ch), bytes(hole)).point(
                lambda v: 255 if v == 128 else 0)
            solid = Image.new("L", (w, h), 0)
            solid.paste(ImageChops.invert(piece), cb)

    if unbounded:
        # 情况 B：底色没有边界 —— 只抹与文字框相交的那几笔
        #
        # 种子范围先比文字框放宽一点，然后**沿笔画反复吸收**紧邻的连通块：
        # 模型给的框常常只圈住文字的大半，紧贴框外的那部分会自成一块连通区
        # （"BANG!" 末尾的感叹号、"…" 的最后一个点都是这样），只从框内取种子就永远
        # 够不到它，最后原文留个尾巴在那儿。每轮把「贴着已抹区域的笔画」吸进来，
        # 直到没有新的为止。
        #
        # 吸收时按面积设限：一个字形很小，而画面上的线条、边框往往一整条连过去，
        # 面积会明显偏大 —— 靠这一条把它们挡在外面。
        #
        # gap 决定「隔多远还算同一串文字」。实测同一串字符的字间距能到 9 像素
        # （加粗字体的 "!" 尤其明显），所以这里按文字框大小取一个够用的值，
        # 太小就只能吸到相邻一个字形，链条断掉。
        #
        # 工作窗口 win 是「允许落笔的范围」，由 _try_erase 按 max_grow 算好传进来；
        # 单独调用（没有这个上下文）时才退回按文字框外扩一点点。详见 _seed_strokes。
        gap = max(6, min(24, int(min(bx1 - bx0, by1 - by0) * 0.15)))
        if win is None:
            sp = max(8, min(48, int(min(bx1 - bx0, by1 - by0) * 0.25)))
            win = (max(0, bx0 - sp), max(0, by0 - sp),
                   min(w, bx1 + sp), min(h, by1 + sp))
        win = _clamp_box(win, w, h)
        if win is None:
            return None

        nonbg = ImageChops.invert(bg_img)          # 255 = 非底色（即将要抹掉的笔画）
        nb = _seed_strokes(nonbg, w, h, (bx0, by0, bx1, by1), win,
                           cap=max(64, int(area * 0.6)))

        max_piece = max(300, int(area * 0.25))     # 单个连通块面积上限
        cap_total = int(area * 6)                  # 吸收总量上限，兜底防失控
        nb = _absorb_strokes(nb, nonbg, w, h, gap, max_piece, cap_total,
                             rounds=6, win=win)

        # 最后一道防线：吸收完还是远超上限，说明前面判错了（种子把画面结构当成字）。
        # 宁可返回 None 让上层退回「盖一块底板」—— 那只会动文字框那么大一块，
        # 也绝不能放着一块能把画面抹花的掩膜过去。
        if nb.count(128) > cap_total:
            return None

        solid = Image.frombytes("L", (w, h), bytes(nb)).point(lambda v: 255 if v == 128 else 0)
        # 笔画的抗锯齿边缘比底色只是略深、够不到阈值，膨胀一圈抹掉，免得留下淡淡的重影。
        # 只在那块附近膨胀：整幅长条漫（720×4000 起）上跑一次排序滤波要 0.1~0.2 秒，
        # 而这一页要试好几个底色候选，白花的都是这个钱。
        sbb = solid.getbbox()
        if sbb:
            pad = 4
            cb = (max(0, sbb[0] - pad), max(0, sbb[1] - pad),
                  min(w, sbb[2] + pad), min(h, sbb[3] + pad))
            solid.paste(solid.crop(cb).filter(ImageFilter.MaxFilter(5)), cb)
        kind = "stroke"
    else:
        kind = "bubble"

    sub = solid.crop((mx0, my0, mx1, my1))
    coverage = (sum(1 for v in sub.tobytes() if v) / area) if area else 0.0

    # 底色够不够均匀？只在**文字框内的底色像素**上量。不均匀说明底下是画面纹理，
    # 糊上去会变成一块脏斑，那就该老实退回「加底板」的方案。
    inner = region.crop((mx0, my0, mx1, my1))
    inner_bg = bg_img.crop((mx0, my0, mx1, my1))
    if not inner_bg.getbbox():
        mad = 255.0
    else:
        dr = ImageChops.difference(inner, Image.new("RGB", inner.size, tuple(bg)))
        rr, gg, bb = dr.split()
        devm = ImageChops.lighter(ImageChops.lighter(rr, gg), bb)
        mad = ImageStat.Stat(devm, inner_bg).mean[0]

    # 「要抹的这块，有多少本来就已经是底色？」
    # 这是筛掉错误底色候选的关键指标。举个例子：白气泡里如果拿黑色当底色，
    # 气泡轮廓那圈黑线会把整个气泡内部包成「孔洞」，于是算出来的待抹区域同样
    # 是一整个气泡 —— 面积、覆盖率都跟正确答案一模一样，但底色是黑的，涂上去
    # 就是一片乌黑。加上这一条立刻就能分辨：正确答案里九成以上的像素本就是底色。
    bg_share = (ImageStat.Stat(bg_img, solid).mean[0] / 255.0) if solid.getbbox() else 0.0

    # 填什么颜色？不用候选色 —— 它是量化过的（白 255 会被并进 248 那一桶），
    # 直接拿它涂会留下淡淡的色差。改成取「待抹区域里本来就是底色的那些像素」的
    # 平均色，得到的是这块底色真实的颜色。
    fill = tuple(int(round(v)) for v in bg)
    if kind == "bubble":
        area_bg = ImageChops.multiply(bg_img, solid)
        if area_bg.getbbox():
            fill = tuple(int(round(v)) for v in ImageStat.Stat(region, area_bg).mean)
    else:
        # 笔画模式：底色不在笔画里，在笔画**周围那一圈**。
        # 早先这里沿用了候选色（量化成 248），白气泡上抹完就留一圈浅灰的字形残影 ——
        # 视觉上像没擦干净。改成取掩膜外扩一圈、且被判为底色的像素的平均色，
        # 白气泡就真的是 255 白。
        sbb2 = solid.getbbox()
        if sbb2:
            p2 = 6
            cb2 = (max(0, sbb2[0] - p2), max(0, sbb2[1] - p2),
                   min(w, sbb2[2] + p2), min(h, sbb2[3] + p2))
            inner_s = solid.crop(cb2)
            ring = ImageChops.subtract(inner_s.filter(ImageFilter.MaxFilter(9)), inner_s)
            area_bg = ImageChops.multiply(bg_img.crop(cb2), ring)
            if area_bg.getbbox():
                fill = tuple(int(round(v)) for v in
                             ImageStat.Stat(region.crop(cb2), area_bg).mean)

    return solid, coverage, mad, bg_share, kind, fill


def _text_width(draw, s: str, font, stroke: int) -> float:
    if not s:
        return 0.0
    x0, _y0, x1, _y1 = draw.textbbox((0, 0), s, font=font, stroke_width=stroke)
    return float(x1 - x0)


_LINE_HEAD_FORBIDDEN = "，。、；：？！）］｝》」』】〕・…—～,.;:?!)]}>%‰℃"
_LINE_TAIL_FORBIDDEN = "（［｛《「『【〔([{<"


def wrap_text(text: str, draw, font, max_w: float, stroke: int = 0) -> List[str]:
    """CJK 换行：没有空格可依，逐字排；标点尽量不落到行首。"""
    lines: List[str] = []
    cur = ""
    for ch in text:
        if ch == "\n":
            lines.append(cur)
            cur = ""
            continue
        if not cur:
            cur = ch
            continue
        if _text_width(draw, cur + ch, font, stroke) <= max_w:
            cur += ch
            continue
        # 溢出：如果这个字是不该出现在行首的标点，就让它挂在行尾（溢出一丁点也认）
        if ch in _LINE_HEAD_FORBIDDEN:
            cur += ch
            lines.append(cur)
            cur = ""
            continue
        # 如果行尾是禁止断行的开引号，把它挪到下一行
        if cur and cur[-1] in _LINE_TAIL_FORBIDDEN and len(cur) > 1:
            moved = cur[-1]
            lines.append(cur[:-1])
            cur = moved + ch
        else:
            lines.append(cur)
            cur = ch
    if cur:
        lines.append(cur)
    return lines or [""]


def _fix_orphan(lines: List[str]) -> List[str]:
    """避免最后一行只剩一个标点（「孤字」）。把上一行末尾的字挪下来作伴。"""
    if len(lines) >= 2 and len(lines[-1]) == 1 and lines[-1] in _LINE_HEAD_FORBIDDEN:
        prev = lines[-2]
        if len(prev) >= 2:
            lines[-2] = prev[:-1]
            lines[-1] = prev[-1] + lines[-1]
    return lines


def layout_text(text: str, box_w: float, box_h: float, fonts: FontBook,
                min_size: int = 12, max_size: int = 96, stroke_ratio: float = 0.10,
                width_slack: float = 1.10):
    """折行 + 选最大可用字号。返回 (font, stroke, lines)。

    这里**刻意不用二分**：对字号来说「放不下」并不是单调的 —— 字号一变，换行位置
    跟着变，大字号反而可能刚刚好放下。二分一旦撞上这种非单调就会停在偏小的解上，
    实测表现出来就是竖长框里的字只有应有的一半大。改成从大到小线性试，取第一个
    能放下的，代价是几十次折行计算，完全可接受。

    width_slack 允许行宽略微溢出：中文标点按排版惯例可以「悬挂」到框外一点点，
    不放开这个口子的话，带标点的句子会被判成放不下，字号一路缩水。
    """
    from PIL import Image, ImageDraw
    draw = ImageDraw.Draw(Image.new("L", (8, 8)))

    lo = max(6, int(min_size))
    hi = max(lo, int(max_size))

    # 单个全角字宽大致与字号成正比，用它估个上界，省掉明显不可能的迭代
    unit = _text_width(draw, "永", fonts.get(100), 0) / 100.0 or 1.0
    hi = min(hi, max(lo, int(box_w / unit * 1.2) + 1), max(lo, int(box_h / 1.26) + 1))

    for size in range(hi, lo - 1, -1):
        font = fonts.get(size)
        stroke = max(0, int(round(size * stroke_ratio)))
        lines = _fix_orphan(wrap_text(text, draw, font, box_w, stroke))
        widest = max((_text_width(draw, ln, font, stroke) for ln in lines), default=0.0)
        line_h = size * 1.26 + stroke * 2
        if widest <= box_w * width_slack and line_h * len(lines) <= box_h:
            return font, stroke, lines

    font = fonts.get(lo)
    stroke = max(0, int(round(lo * stroke_ratio)))
    return font, stroke, _fix_orphan(wrap_text(text, draw, font, box_w, stroke))


@dataclass
class RenderOptions:
    style: str = "auto"          # auto | bubble | box
    min_font: int = 12
    max_font: int = 96
    erase_thresh: int = 64       # 与底色的最大通道差，越大抹得越狠
    stroke_ratio: float = 0.10
    min_coverage: float = 0.55   # 「气泡」结果要覆盖文字框多大比例才算抹干净
    min_any_frac: float = 0.03   # 待抹区域至少要占文字框这么大，否则等于什么都没抠到
    max_mad: float = 26.0        # 底色均匀度上限，超过就说明抠到画面纹理了
    max_grow: float = 0.90       # 落笔范围最多比文字框外扩多少倍（安全底线）
    max_solid_ratio: float = 5.0  # 底色连通区 / 文字框面积 的上限；超过就认为它没有边界
    min_bg_share: float = 0.55   # 「气泡」结果里本该就是底色的像素占比下限（筛错误底色）
    min_stroke_frac: float = 0.02  # 「笔画」结果的覆盖度下限：至少得真的找到一点笔画
    max_stroke_frac: float = 0.80  # 「笔画」结果的覆盖度上限：占了大半框多半是判错了
    translate_sfx: bool = True


def render_page(src: Path, blocks: Sequence[Block], fonts: FontBook,
                dst: Optional[Path] = None, opt: Optional[RenderOptions] = None,
                log: Optional[Callable[[str], None]] = None) -> Path:
    """把译文嵌进原图。返回输出文件路径。"""
    from PIL import Image, ImageDraw

    opt = opt or RenderOptions()
    log = log or (lambda m: None)

    with Image.open(src) as im:
        im = im.convert("RGB")
        w, h = im.size
        if w * h > 80_000_000:
            raise TranslateError(f"图片过大（{w}x{h}），跳过以免占用过多内存。")

        for blk in blocks:
            box = _clamp_box(blk.box, w, h)
            if box is None:
                continue
            x0, y0, x1, y1 = box
            bw, bh = x1 - x0, y1 - y0

            # 抹掉原文。抠不出干净底色时退化成「把文字框整块糊成底色」：
            # 显式 --style box 画带描边的底板；自动模式只把框内涂成底色，
            # 因为那种情况下底色已判定是均匀的，涂上去和周围融为一体。
            #
            # 注意这里必须显式判断成功与否 —— 早先的写法把 _try_erase 的返回值
            # 直接赋给 used_style，再拿它和字符串 "box" 比，auto 模式下永远不相等，
            # 结果是抹字失败时既不抹也不盖，原文就那么留在了译文底下。
            erase_bbox = None
            if opt.style == "box":
                _draw_box(im, box, _bg_around(im, box, w, h), outline=True)
            else:
                erase_bbox = _try_erase(im, box, opt, log)
                if erase_bbox is None:
                    _draw_box(im, box, _bg_around(im, box, w, h), outline=False)

            # 排版区域：比文字框略微放大一点，但只放一点点 ——
            # 模型给的框通常已经贴着文字，中文行宽和英文不同，放太多会让译文顶到
            # 气泡轮廓上（气泡里最忌讳把字压到边框线上）。
            inset = 0.04
            area = (max(0, x0 - int(bw * inset)), max(0, y0 - int(bh * inset)),
                    min(w, x1 + int(bw * inset)), min(h, y1 + int(bh * inset)))
            aw, ah = area[2] - area[0], area[3] - area[1]
            if aw < 6 or ah < 6:
                continue

            font, stroke, lines = layout_text(
                blk.zh, aw, ah, fonts,
                min_size=opt.min_font, max_size=min(opt.max_font, max(12, int(ah))),
                stroke_ratio=opt.stroke_ratio)

            draw = ImageDraw.Draw(im)
            line_h = font.size * 1.26 + stroke * 2
            total = line_h * len(lines)
            cx = (area[0] + area[2]) / 2
            cy = (area[1] + area[3]) / 2
            if erase_bbox:
                # 居中基准换成「实际抹掉的那块区域」—— 模型框和气泡常常不重合，
                # 照框居中会把译文推到气泡边上，按抹掉的范围居中才落在正中间。
                # 夹一下，免得异常大的抹除范围把译文甩到画面另一头。
                bx0, by0, bx1, by1 = erase_bbox
                lim = max(bw, bh)
                cx = min(max((bx0 + bx1) / 2, x0 - lim), x1 + lim)
                cy = min(max((by0 + by1) / 2, y0 - lim), y1 + lim)
            top = cy - total / 2

            # 深色文字配浅色描边，反之亦然
            try:
                bg_lum = _luminance(im.getpixel((int(cx), int(top - 2))))
            except Exception:  # noqa: BLE001
                bg_lum = 255.0
            if bg_lum > 140:
                fill, stroke_fill = (16, 16, 16), (255, 255, 255)
            else:
                fill, stroke_fill = (250, 250, 250), (0, 0, 0)

            for i, ln in enumerate(lines):
                draw.text((cx, top + line_h * i + line_h / 2), ln, font=font,
                          fill=fill, anchor="mm",
                          stroke_width=stroke, stroke_fill=stroke_fill)

        dst = dst or (src.parent / OUT_DIR_NAME / src.name)
        dst.parent.mkdir(parents=True, exist_ok=True)
        ext = src.suffix.lower()
        if ext in (".jpg", ".jpeg"):
            im.save(dst, quality=92, subsampling=0)
        elif ext == ".png":
            im.save(dst, optimize=True)
        elif ext == ".webp":
            im.save(dst, quality=92, method=4)
        else:
            im.save(dst)
    return dst


def _clamp_box(box, w: int, h: int) -> Optional[Tuple[int, int, int, int]]:
    x0, y0, x1, y1 = box
    x0, y0 = max(0, int(x0)), max(0, int(y0))
    x1, y1 = min(w, int(x1)), min(h, int(y1))
    if x1 - x0 < 4 or y1 - y0 < 4:
        return None
    return x0, y0, x1, y1


def _pick_bg(region, box: Tuple[int, int, int, int], opt: "RenderOptions",
             win: Optional[Tuple[int, int, int, int]] = None):
    """挑一个可用的底色判定。返回 (mask, fill, mad, kind, coverage) 或 None。

    传入的 region 应当是**整个画布**、box 是原始文字框 —— 判定气泡还是笔画要用到
    面积上限（见 _erase_mask），而那个上限只在全画布上才有意义。

    **候选按可信度排序，取第一个通过全部检查的**，不做跨类型打分比大小。这一点是
    踩过坑才定下来的：早先是「气泡结果优先，同分再比覆盖率」，结果拟声词压在画面上
    时，某个恰好也满足「气泡」形状的错误底色（框内一小块杂色）会凭类型优势压过正确
    的笔画结果，最后整个文字块被判为无法处理而放弃。正确底色本来就应该从「文字框里
    占得最多的那个颜色」开始试 —— 文字是画在底色上的，底色必然占主导。

    每个候选依次试 3px、7px 两档封口强度（封口补掉轮廓上的小缺口）。
    通过的检查：底色均匀（mad）、待抹区域成规模且能把文字框盖住（覆盖率下限），
    「气泡」结果还要求待抹区域里本来就有大部分是底色（bg_share）。
    """
    cbox = _clamp_box(box, *region.size)
    if cbox is None:
        return None
    x0, y0, x1, y1 = cbox
    base_area = float((x1 - x0) * (y1 - y0))
    inner = region.crop(cbox)

    cands: List[Tuple[int, int, int]] = []
    cands += _mode_colors(inner, 3)              # 文字框内出现最多的颜色：最可能是底色
    cands += _mode_colors(region, 2)             # 整页出现最多的颜色：兜底
    cands += [(255, 255, 255), (20, 20, 20)]     # 黑白兜底
    uniq: List[Tuple[int, int, int]] = []
    for c in cands:
        c = (int(c[0]), int(c[1]), int(c[2]))
        # 与已试过的候选太接近就不必再试：二值化结果几乎一样，只会白跑一遍
        if all(max(abs(c[i] - u[i]) for i in range(3)) >= opt.erase_thresh for u in uniq):
            uniq.append(c)

    # 便宜的预筛：这个颜色在文字框里到底占多大比例。
    #
    # 一次 _erase_mask 要在整幅画面上做封口 + 洪水填充 —— 720×4700 的长条漫上
    # 光 MaxFilter 就要 0.2~1 秒，白/黑这种兜底候选在白气泡里只占 2%，
    # 为它们跑一遍纯属浪费。文字是画在底色上的，真底色必然占框内的大头，
    # 所以按占比先刷掉一批是安全的；**只筛不重排**，可信度顺序保持不变。
    scored = [(c, _near_share(inner, c, opt.erase_thresh)) for c in uniq]
    kept = [c for c, s in scored if s >= 0.10]
    if not kept:                             # 全都很少见才退回按占比取前三个
        kept = [c for c, _s in sorted(scored, key=lambda p: -p[1])[:3]]
    uniq = kept

    limit = int(base_area * opt.max_solid_ratio)
    for bg in uniq:
        for seal in (3, 7):
            got = _erase_mask(region, cbox, cbox, bg, opt.erase_thresh,
                              seal=seal, limit=limit, win=win)
            if not got:
                break                       # 这个底色抠不出东西，换下一个候选
            mask, coverage, mad, bg_share, kind, fill = got
            if mad > opt.max_mad or coverage < opt.min_any_frac:
                continue
            if kind == "bubble":
                if bg_share < opt.min_bg_share or coverage < opt.min_coverage:
                    continue
            elif not (opt.min_stroke_frac <= coverage <= opt.max_stroke_frac):
                continue
            return mask, fill, mad, kind, coverage
    return None


def _try_erase(im, box, opt: "RenderOptions", log) -> Optional[Tuple[int, int, int, int]]:
    """抹掉框内原文。成功返回落笔区域的包围盒（供排版做居中基准），失败返回 None。

    落笔范围被硬性限制在「文字框 + 有限外扩」之内（max_grow）。这是安全底线：
    万一底色判定还是失手（比如气泡轮廓有缝、填充漏到画面上），最坏结果也只是文字框
    附近一小块被平掉，不会糊掉整格画面。

    为什么这里**不再做「逐档放大文字框」**：那套逻辑以「笔画有没有贴着放大框的边」
    作为继续放大的条件，可放大后的框会把气泡轮廓圈进来，于是笔画永远"贴边"，一路
    放大到上限才罢休，反而把正常气泡判掉。改成在**全画布**上做一次底色判定、再用
    面积上限区分气泡与笔画（见 _erase_mask），就不再需要这种试探。
    """
    from PIL import Image, ImageChops, ImageDraw

    w, h = im.size
    cbox = _clamp_box(box, w, h)
    if cbox is None:
        return None
    x0, y0, x1, y1 = cbox
    bw, bh = x1 - x0, y1 - y0

    # 允许落笔的范围。这个范围同时也是**笔画抹除的工作窗口** —— 交给 _pick_bg：
    # 窗口边界 = 「抹错最多能抹到哪」的边界，所以窗口里不会出现本来就不该动的内容，
    # 也就不会出现「边界切在字中间、末尾那半截被当成画面结构丢掉」的怪事。
    pad_x, pad_y = int(bw * opt.max_grow), int(bh * opt.max_grow)
    ax0, ay0 = max(0, x0 - pad_x), max(0, y0 - pad_y)
    ax1, ay1 = min(w, x1 + pad_x), min(h, y1 + pad_y)
    allow = _clamp_box((ax0, ay0, ax1, ay1), w, h)
    if allow is None:
        return None

    # 判定在整个画布上做：气泡常常和整页差不多宽，任何比画布小的裁剪框都会把它切断
    region = im if im.mode == "RGB" else im.convert("RGB")
    got = _pick_bg(region, cbox, opt, win=allow)
    if got is None:
        return None
    mask, fill, mad, kind, _coverage = got

    allowed = Image.new("L", (w, h), 0)
    ImageDraw.Draw(allowed).rectangle((ax0, ay0, max(ax0, ax1 - 1), max(ay0, ay1 - 1)),
                                      fill=255)
    outer = ImageChops.multiply(mask, allowed)

    # 覆盖率按**原始文字框**算（上面的 _coverage 也是同一口径，这里限制落笔范围后复核）
    sub = outer.crop((x0, y0, x1, y1))
    cov = sum(1 for v in sub.tobytes() if v) / float(bw * bh)
    if kind == "bubble":
        if cov < opt.min_coverage:
            return None
    elif not (opt.min_stroke_frac <= cov <= opt.max_stroke_frac):
        return None

    filled = region.copy()
    filled.paste(fill, (0, 0, w, h), outer)
    if region is im:
        im.paste(filled, (0, 0))
    else:
        im.paste(filled.convert(im.mode), (0, 0))
    where = "气泡底色" if kind == "bubble" else "原文笔画"
    log(f"    · 抹字 {bw}x{bh}  抹{where}  底色 #{fill[0]:02x}{fill[1]:02x}{fill[2]:02x}"
        f"  覆盖 {cov * 100:.0f}%  均匀度 {mad:.1f}")
    # 返回落笔区域的包围盒：排版时拿它做**居中基准**。
    # 模型给的位置框常常和气泡不重合（偏左偏右都常见），照着框居中就会把译文推到
    # 气泡轮廓上；按实际抹掉的这块底色居中，译文才会落在气泡正中间。字号仍然按框来定，
    # 所以尺寸不会被气泡大小带跑。
    return outer.getbbox()


def _bg_around(im, box, w: int, h: int) -> Tuple[int, int, int]:
    """取文字框四周一圈的众数色，作为「把这块糊成什么颜色」的依据。"""
    x0, y0, x1, y1 = box
    return _local_bg_color(im.crop((max(0, x0 - 8), max(0, y0 - 8),
                                    min(w, x1 + 8), min(h, y1 + 8))))


def _draw_box(im, box, bg, outline: bool = True) -> None:
    """扣不出干净底色的兜底：把文字框整块盖掉。

    outline=True  —— 显式 --style box 时用，带一圈描边，看起来是主动加的底板。
    outline=False —— 自动模式抠图失败时的降级。这种情况下底色本身已经判定是均匀的，
                     只把框内涂成底色就能和周围融为一体，加描边反而突兀。
    """
    from PIL import ImageDraw
    x0, y0, x1, y1 = box
    pad = max(2, int(min(x1 - x0, y1 - y0) * 0.18)) if outline else 3
    x0, y0, x1, y1 = x0 - pad, y0 - pad, x1 + pad, y1 + pad
    draw = ImageDraw.Draw(im)
    if outline:
        # 显式 --style box：用户就是要一块带描边的底板，用干净的黑白，看起来是主动加的
        light = _luminance(bg) > 140
        draw.rectangle((x0, y0, x1, y1),
                       fill=(255, 255, 255) if light else (24, 24, 24),
                       outline=(40, 40, 40) if light else (235, 235, 235), width=2)
    else:
        # 自动模式的降级路径：底色本身已经判定是均匀的，涂成**它自己的颜色**才能
        # 和周围融为一体。这里早先写死纯白/纯黑，页面底色是 #f8f8f8 时就会留下
        # 一块比周围更亮的白斑 —— 注释说的和代码做的不是一回事。
        draw.rectangle((x0, y0, x1, y1), fill=tuple(int(v) for v in bg))


# --------------------------------------------------------------------------
# 缓存
# --------------------------------------------------------------------------

class TranslateCache:
    """按「图片内容 + 模型 + 提示词版本」缓存翻译结果。"""

    def __init__(self, folder: Path) -> None:
        self.path = folder / CACHE_NAME
        self.data: Dict[str, dict] = {}
        self.dirty = False
        try:
            if self.path.is_file():
                obj = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(obj, dict):
                    self.data = obj
        except (OSError, json.JSONDecodeError):
            self.data = {}

    @staticmethod
    def key(data: bytes, model: str, sfx: bool, engine: str = "vision") -> str:
        """缓存键。

        engine 必须进键 —— 否则视觉引擎的结果会被 OCR 引擎直接复用，
        换了引擎却看不到任何变化，会误以为新引擎没生效。
        engine 放在末尾且 vision 时不加后缀：这样老的视觉缓存仍然有效，
        不然升级一下就得把翻过的章节全部重翻一遍（真金白银）。
        """
        h = hashlib.sha1(data).hexdigest()[:16]
        tag = "" if engine == "vision" else f":{engine}"
        return f"{PROMPT_VERSION}:{model}:{int(sfx)}:{h}{tag}"

    def get(self, k: str) -> Optional[dict]:
        v = self.data.get(k)
        return v if isinstance(v, dict) else None

    def put(self, k: str, lang: str, blocks: Sequence[Block], size: Tuple[int, int],
            sync: bool = False) -> None:
        w, h = size
        self.data[k] = {"lang": lang,
                        "blocks": [b.as_dict(w, h) for b in blocks]}
        self.dirty = True
        # sync=True：每页翻完立刻落盘（断点续传），中途停止/崩溃也不丢已翻的页
        if sync:
            self.flush()

    def flush(self) -> None:
        if not self.dirty:
            return
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(self.path)
            self.dirty = False
        except OSError:
            pass


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------

def page_sort_key(p: Path) -> Tuple:
    """按「文件名里的数字」排序，和下载器的页码命名保持一致。"""
    m = re.match(r"^0*(\d{1,4})(?:[._-]\d{1,3})?", p.stem)
    return (0, int(m.group(1)), p.name) if m else (1, 0, p.name)


def list_page_images(folder: Path, exclude_out: bool = True) -> List[Path]:
    if exclude_out and folder.name == OUT_DIR_NAME:
        return []
    out = [p for p in folder.iterdir()
           if p.is_file() and p.suffix.lower() in IMG_EXTS and not p.name.startswith(".")]
    return sorted(out, key=page_sort_key)


def parse_page_range(spec: str) -> Optional[Callable[[int], bool]]:
    """把 "1-5,8,12-" 变成判定函数。空串表示全选。"""
    spec = (spec or "").strip()
    if not spec:
        return None
    rules: List[Tuple[int, int]] = []
    for part in re.split(r"[,，\s]+", spec):
        if not part:
            continue
        m = re.match(r"^(\d+)\s*[-~]\s*(\d+)$", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            rules.append((min(a, b), max(a, b)))
            continue
        m = re.match(r"^(\d+)\s*[-~]$", part)
        if m:
            rules.append((int(m.group(1)), 10 ** 9))
            continue
        m = re.match(r"^[-~]\s*(\d+)$", part)
        if m:
            rules.append((1, int(m.group(1))))
            continue
        if part.isdigit():
            rules.append((int(part), int(part)))
            continue
        raise TranslateError(f"看不懂的页码范围：{part!r}（示例：1-5,8,12-）")

    def ok(i: int) -> bool:
        return any(a <= i <= b for a, b in rules)
    return ok


def mime_of(p: Path) -> str:
    s = p.suffix.lower()
    return {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
            ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp",
            ".avif": "image/avif"}.get(s, "image/jpeg")


def image_size_from_bytes(data: bytes) -> Optional[Tuple[int, int]]:
    """纯标准库读图片宽高（PNG / JPEG / GIF / BMP / WebP）。

    为什么需要它：模型返回的是 0~1000 的归一化坐标，换算成像素必须先知道图片尺寸。
    没装 Pillow 时如果拿不到尺寸，坐标就没法定位、整页译文都会丢。所以这里不依赖
    任何第三方库，从文件头直接把宽高读出来。
    """
    if len(data) < 26:
        return None
    try:
        if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
            w, h = struct.unpack(">II", data[16:24])
            return int(w), int(h)

        if data[:6] in (b"GIF87a", b"GIF89a"):
            w, h = struct.unpack("<HH", data[6:10])
            return int(w), int(h)

        if data[:2] == b"BM":
            w, h = struct.unpack("<ii", data[18:26])
            return abs(int(w)), abs(int(h))

        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            fmt = data[12:16]
            if fmt == b"VP8X":
                return (int.from_bytes(data[24:27], "little") + 1,
                        int.from_bytes(data[27:30], "little") + 1)
            if fmt == b"VP8 ":
                i = data.find(b"\x9d\x01\x2a", 20)
                if i != -1 and i + 7 <= len(data):
                    return (int.from_bytes(data[i + 3:i + 5], "little") & 0x3FFF,
                            int.from_bytes(data[i + 5:i + 7], "little") & 0x3FFF)
            if fmt == b"VP8L" and len(data) >= 25:
                b0, b1, b2, b3 = data[21], data[22], data[23], data[24]
                return (((b1 & 0x3F) << 8 | b0) + 1,
                        ((b3 & 0x0F) << 10 | b2 << 2 | (b1 & 0xC0) >> 6) + 1)

        if data[:2] == b"\xff\xd8":                      # JPEG：扫描到 SOFn 段
            i, n = 2, len(data)
            while i + 9 < n:
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                    i += 2
                    continue
                seg_len = int.from_bytes(data[i + 2:i + 4], "big")
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                              0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    return (int.from_bytes(data[i + 7:i + 9], "big"),
                            int.from_bytes(data[i + 5:i + 7], "big"))
                i += 2 + max(2, seg_len)
    except (struct.error, IndexError, ValueError):
        return None
    return None


def _pil_size(data: bytes) -> Optional[Tuple[int, int]]:
    try:
        import io as _io
        from PIL import Image
        with Image.open(_io.BytesIO(data)) as im:
            return im.size
    except Exception:  # noqa: BLE001
        return None


@dataclass
class TranslateOptions:
    mode: str = "overlay"            # overlay | text | json | all
    save_text: bool = False          # 即使 overlay/只出图，也额外落盘 译文.txt
    render: RenderOptions = field(default_factory=RenderOptions)
    jobs: int = 3
    overwrite: bool = False          # 忽略缓存，全部重翻
    pages: str = ""
    pack_cbz: bool = False
    fonts_path: str = ""
    dry_run: bool = False

    # ---- 引擎：vision（视觉大模型一条龙）| ocr（本地识别 + 免费接口翻译）
    #            | paddle（PaddleOCR-VL 在线识别 + 免费接口翻译）
    #            | ppocr（PP-OCRv6 在线识别 + 免费接口翻译）
    #            | umi（Umi-OCR 本地 HTTP 服务识别 + 免费接口翻译）----
    engine: str = "vision"

    # ---- OCR 引擎参数（engine=ocr 时生效）----
    ocr_lang: str = "auto"
    ocr_rec_model: str = ""
    ocr_slice_h: int = 1200
    ocr_slice_overlap: int = 150
    ocr_min_score: float = 0.5
    ocr_min_chars: int = 2
    ocr_gap_ratio: float = 0.85
    ocr_drop_watermark: bool = True
    ocr_extra_watermarks: str = ""

    # ---- PaddleOCR-VL 参数（engine=paddle 时生效）----
    # 三个「识别 + 免费翻译」引擎共用下面那组 OCR 参数里的水印/最短字数开关，
    # 因为「哪些字不该翻」这件事跟用哪个识别器无关。
    paddle_token: str = ""
    paddle_model: str = "PaddleOCR-VL-1.6"
    paddle_base: str = ""
    paddle_wait: float = 300.0
    paddle_timeout: float = 60.0
    paddle_image_blocks: bool = False
    # 兜底：主力识别器某一页一个字都没给出来（或整章用不了）时，用本地 RapidOCR
    # 补这一页。默认开 —— 这样既能吃到主力引擎的识别质量，又不会整页留白。
    # paddle / ppocr / umi 三个引擎共用这一个开关。
    engine_fallback: bool = True

    # ---- PP-OCRv6 参数（engine=ppocr 时生效）----
    # 和 paddle 同一个在线服务、同一个 token，只是任务类型是 ocr（行级框）而不是
    # doc_parsing（版面区域框）。地址/等待/超时这些复用了上面的 paddle_* 参数。
    ppocr_model: str = "PP-OCRv6"

    # ---- Umi-OCR 参数（engine=umi 时生效）----
    # Umi-OCR 是**本机**的一个独立程序（免费开源、纯离线），自带 PaddleOCR-json /
    # RapidOCR-json 引擎，并在 1224 端口暴露 HTTP 服务。所以它不花钱、不联网，
    # 但要求那个程序正在运行 —— 这一点和上面两个在线引擎的失败模式正好相反。
    umi_url: str = "http://127.0.0.1:1224"
    umi_lang: str = ""            # 人话或模型路径都行（English / ko / models/config_en.txt）
    umi_options: str = ""         # 额外参数（JSON 串），最后合并
    # 切片高度：**0 = 不切（默认）**。实测整页送和切片 1200 的成块数一样，
    # 但请求少 4 倍、还更快（见 manga18_umi 模块说明）。给正数才切片（要 Pillow）。
    umi_slice_h: int = 0

    # ---- 本地汉化服务参数（engine=local 时生效）----
    # 指的是 manga-ocr（https://github.com/nickilchen/manga-ocr）那个 FastAPI 服务：
    # PP-OCRv5 识别 + OPUS-MT/NLLB 离线翻译 + 气泡擦除回填，一条龙且完全离线。
    # 和其它引擎最大的不同：**译文是服务端给的**，不走下面的免费翻译链。
    local_url: str = "http://127.0.0.1:8000"
    local_timeout: float = 180.0      # 单页请求超时（秒）
    local_hq: bool = False            # 极致精度：VLM 逐气泡精识别，一页 2~3 分钟
    local_hq_wait: float = 900.0      # 极致精度单页最长等待
    local_auth: str = ""              # 服务放在带 Basic Auth 的反代后面时用：user:pass
    # 嵌字由谁做：self = 用本项目的渲染（可调字体/字号/风格，和别的引擎一致）；
    # service = 直接用服务端回填好的图（它的气泡擦除是专门为漫画调的）。
    local_render: str = "self"

    # ---- 大模型翻译参数（engine=llm 时生效）----
    # 和 vision 的区别：vision 是「模型看图，自己找框 + 翻译」；llm 是
    # 「本地 OCR 找框认字，模型只翻文本」。后者便宜、快、可控，且能用上
    # 文本能力更强的模型（DeepSeek 之类没有视觉的）。框的准确度靠 OCR，
    # 译文的连贯性靠整页批量 —— 两边各干擅长的事。
    llm_provider: str = ""
    llm_base: str = ""
    llm_key: str = ""
    llm_model: str = ""
    llm_temperature: float = 0.3
    llm_batch: int = 24
    llm_glossary: str = ""
    llm_context: int = 8
    llm_hq: bool = False                   # 最高准确率：服务端 VLM 逐气泡识别原文，再交 LLM 翻译

    # ---- v3.2 整页流水线参数（engine=v3 时生效）----
    # 检测 RT-DETR + 行分割 DBNet + 双 OCR（Qota / Manga-ft）+ 字形级擦除（SAM/LaMa）
    # + 中文排版。翻译交给站点现有的翻译链（v3_translate 选），不强制 Tri-1.8B。
    v3_model_dir: str = ""          # 模型目录，空 = MANGA_V3_MODEL_DIR 或 models/v3
    v3_render: str = "v3"           # v3 = 流水线自己的 SAM 字形擦除+排版；self = 用本项目渲染器
    v3_sam: bool = True             # text_free 用 SAM 字形级 mask（缺模型自动回退）
    v3_lama: bool = True            # 擦除后用 LaMa 补背景（缺模型自动回退 TELEA）
    v3_ft: bool = True              # text_free 用 Manga-ft VLM 识别（缺模型自动回退 Qota）
    v3_translate: str = "auto"      # auto | llm | localmt | free | tri

    # ---- 免费翻译链参数（走 ocr / paddle / ppocr / umi 任何一个都要用）----
    # 这一组不属于某个识别引擎：识别完之后，把**文本**交给免费接口去翻，
    # 这一步四条路完全一样。
    mt_providers: str = ""
    mt_target: str = "zh-CN"
    mt_glossary: str = ""
    mt_timeout: float = 12.0
    mt_probe: bool = True
    mt_lingva_instance: str = ""
    mt_libre_instance: str = ""

    @property
    def paddle_fallback(self) -> bool:
        """旧名字，保留读取兼容（`engine_fallback` 才是正式字段）。

        这个开关早先是 paddle 专属的，现在三个引擎都用它，名字就跟着改了。
        留着别名是为了不让老配置文件/老脚本读不到它 —— 别名只读不改。
        """
        return bool(self.engine_fallback)

    @property
    def use_ocr(self) -> bool:
        return (self.engine or "vision").lower() == "ocr"

    @property
    def use_paddle(self) -> bool:
        return (self.engine or "vision").lower() == "paddle"

    @property
    def use_ppocr(self) -> bool:
        return (self.engine or "vision").lower() == "ppocr"

    @property
    def use_umi(self) -> bool:
        return (self.engine or "vision").lower() == "umi"

    @property
    def use_local(self) -> bool:
        return (self.engine or "vision").lower() == "local"

    @property
    def use_localmt(self) -> bool:
        """完整离线：本地 OCR 识别 + 本地 NLLB 翻译，全程不联网。"""
        return (self.engine or "vision").lower() == "localmt"

    @property
    def use_llm(self) -> bool:
        """本地 OCR 识别 + 大模型翻译（云端 API 或本机 vLLM/Ollama）。"""
        return (self.engine or "vision").lower() == "llm"

    @property
    def use_v3(self) -> bool:
        """v3.2 整页流水线（RT-DETR 检测 + 双 OCR + SAM/LaMa 字形擦除 + 排版）。"""
        return (self.engine or "vision").lower() in ("v3", "v3.2", "v32", "pipeline3")

    @property
    def service_render(self) -> bool:
        """嵌字交给本地服务去做（而不是我们自己画）。"""
        return self.use_local and (self.local_render or "self").lower() == "service"

    @property
    def recognized_engine(self) -> bool:
        """四个「先识别、再用免费接口翻译」的引擎共用同一条下游。

        渲染层只认 Block，所以这几条路除了「谁给的字和框」以外完全一样 ——
        下游代码一份就够，别复制。
        """
        return (self.use_ocr or self.use_paddle or self.use_ppocr
                or self.use_umi or self.use_localmt or self.use_llm)

    @property
    def engine_tag(self) -> str:
        """缓存键里的引擎标记。**识别相关的设置都算进来。**

        换模型、换语种、改水印表，识别结果就变了。缓存键不带这些，就会出现
        「改了设置但输出没变」，而且**日志里完全看不出来** —— 这类静默失效
        这个项目踩过（免费翻译那边的陈旧缓存），所以这里宁可让缓存多失效几次。

        标记写成 `引擎-摘要` 而不是把设置原文拼进去：键太长会影响可读性，
        摘要保持 8 位十六进制，排查时能靠前缀认出是哪个引擎。
        vision 不加后缀，这样老的视觉缓存仍然有效（省的是真金白银）。
        """
        e = (self.engine or "vision").lower()
        if e == "paddle":
            parts = [self.paddle_model or "default",
                     "imgblk" if self.paddle_image_blocks else "",
                     "fb" if self.engine_fallback else "nofb",
                     f"mc{int(self.ocr_min_chars)}",
                     "" if self.ocr_drop_watermark else "keepwm",
                     self.ocr_extra_watermarks or ""]
        elif e == "ppocr":
            # ppocr 是行级框 + 气泡聚合，几何判据（gap/x_overlap）会改变成块结果，
            # 所以也要进摘要；"fb" 段表示失败时降级到本地 OCR（与 paddle 同款兜底）。
            parts = [self.ppocr_model or "default",
                     "fb" if self.engine_fallback else "nofb",
                     f"mc{int(self.ocr_min_chars)}",
                     f"ms{self.ocr_min_score:.2f}",
                     f"gr{self.ocr_gap_ratio:.2f}",
                     "" if self.ocr_drop_watermark else "keepwm",
                     self.ocr_extra_watermarks or ""]
        elif e == "umi":
            # umi 也是行级框 + 气泡聚合，所以几何判据同样要进摘要。
            # 注意**地址不进摘要**：换个端口/Umi 换个版本，识别结果并不该变，
            # 把地址算进去会让"从 1224 换到 1225"这种纯部署改动白刷一遍缓存。
            # 但语言、用户自定义 options、切片高度都真的会改变输出，必须进。
            parts = [self.umi_lang or "default",
                     self.umi_options or "",
                     f"h{int(self.umi_slice_h)}",
                     "fb" if self.engine_fallback else "nofb",
                     f"mc{int(self.ocr_min_chars)}",
                     f"ms{self.ocr_min_score:.2f}",
                     f"gr{self.ocr_gap_ratio:.2f}",
                     "" if self.ocr_drop_watermark else "keepwm",
                     self.ocr_extra_watermarks or ""]
        elif e == "local":
            # 服务端换了模型/换了版本，译文就变了；但地址不进摘要（同 umi 的理由）。
            # local_render 也要进：它决定「我们画」还是「服务画」，产出图不一样。
            parts = ["hq" if self.local_hq else "fast",
                     "svc" if (self.local_render or "self").lower() == "service" else "self",
                     "" if self.render.translate_sfx else "nosfx"]
        elif e in ("v3", "v3.2", "v32", "pipeline3"):
            # v3 流水线：识别模型固定（RT-DETR + DBNet + Qota/FT），但开关会改变
            # 结果（关 SAM 换擦除算法、关 FT 换 OCR 回退、换渲染器出图不同、换翻译
            # 后端译文不同），全部进摘要。翻译后端用哪个模型由 llm_* 等参数决定，
            # 那部分本来就会改变缓存内容，这里只记后端类型。
            # ref2：接入层对齐参考流水线（保留 rect 元数据 / Tri 优先 / 简化重试），
            # 旧版本缓存的 v3 块缺少 rect 且可能来自 NLLB，必须整体失效重算
            parts = ["ref2",
                     "sam" if self.v3_sam else "nosam",
                     "lama" if self.v3_lama else "nolama",
                     "ft" if self.v3_ft else "noft",
                     f"r-{(self.v3_render or 'v3').lower()}",
                     f"mt-{(self.v3_translate or 'auto').lower()}",
                     "sfx" if self.render.translate_sfx else "nosfx"]
            e = "v3"
        elif e in ("ocr", "localmt", "llm"):
            # localmt / llm 与 ocr 用同一套识别参数；翻译引擎不同靠前缀 e 区分，缓存不会串。
            # llm 还要把模型名、术语表、上下文条数算进去 —— 换模型/改术语表译文就变了，
            # 不带上就会出现「设置改了但输出没变」的静默失效。
            parts = [self.ocr_lang or "auto", self.ocr_rec_model or "",
                     f"h{int(self.ocr_slice_h)}", f"ov{int(self.ocr_slice_overlap)}",
                     f"mc{int(self.ocr_min_chars)}",
                     "" if self.ocr_drop_watermark else "keepwm",
                     self.ocr_extra_watermarks or ""]
            if e == "llm":
                gl = (hashlib.sha1(self.llm_glossary.encode("utf-8")).hexdigest()[:8]
                      if self.llm_glossary else "nogl")
                parts += [self.llm_model or "default", f"gl{gl}",
                          f"ctx{int(self.llm_context)}", f"t{self.llm_temperature:.2f}",
                          "vhq" if self.llm_hq else ""]
        else:
            return "vision"
        sig = hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:8]
        return f"{e}-{sig}"

    @property
    def want_overlay(self) -> bool:
        return self.mode in ("overlay", "all")

    @property
    def want_text(self) -> bool:
        return self.save_text or self.mode in ("text", "all")

    @property
    def want_json(self) -> bool:
        return self.mode in ("json", "all")


@dataclass
class ChapterReport:
    folder: Path
    pages: List[PageResult] = field(default_factory=list)
    error: str = ""

    @property
    def ok_pages(self) -> int:
        return sum(1 for p in self.pages if p.ok)

    @property
    def blocks(self) -> int:
        return sum(len(p.blocks) for p in self.pages)

    @property
    def failed(self) -> List[PageResult]:
        return [p for p in self.pages if p.error]


class Translator:
    def __init__(self, client: Optional[VisionClient], cfg: ApiConfig,
                 log: Optional[Callable[[str], None]] = None,
                 on_progress: Optional[Callable[[int, int], None]] = None,
                 stop_flag: Optional[Callable[[], bool]] = None,
                 mt=None) -> None:
        self.client = client
        self.cfg = cfg
        self.log = log or (lambda m: None)
        self.on_progress = on_progress or (lambda d, t: None)
        self.stop_flag = stop_flag or (lambda: False)
        # OCR 引擎与免费翻译链都是惰性建的：走视觉引擎时一个字节都不加载
        self._ocr = None
        self._paddle = None
        self._ppocr = None
        self._umi = None
        self._local = None
        self._v3 = None                 # v3.2 流水线引擎（惰性加载，模型/依赖都不轻）
        self._mt = mt
        self._paddle_disabled = False   # token 缺失/接口不通时整章降级到本地 OCR
        self._ppocr_disabled = False    # 同上，PP-OCRv6 那条路单独记
        self._umi_disabled = False      # 同上，Umi-OCR 那条路单独记
        self._local_disabled = False    # 同上，本地汉化服务那条路单独记
        # 本机 RapidOCR 装没装：CPU webapp 镜像故意不带（识别交给 ocr 服务）。
        # 只探一次，避免每页重复 import。
        self._local_ocr_checked = False
        self._local_ocr_ok = False
        # 本地服务直接出的成品图（opt.service_render 时才用），按页暂存，用完即删
        self._svc_img: Dict[Path, bytes] = {}
        # service 出图失败时才惰性加载的兜底字体（正常情况下走不到）
        self._fonts_cache = None
        self._probed = False
        self._init_lock = threading.Lock()
        self._v3_auto_backend = None    # v3 auto 选定后固定，避免逐页重探
        self._v3_auto_lock = threading.Lock()
        self._v3_tri = None             # Tri-1.8B 全局只加载一次（跨页缓存）
        self._v3_tri_lock = threading.Lock()

    # -- 引擎装配 ---------------------------------------------------------
    def _ocr_engine(self, opt: TranslateOptions):
        if self._ocr is not None:
            return self._ocr
        with self._init_lock:
            if self._ocr is not None:
                return self._ocr
            try:
                import manga18_ocr as ocr
            except ImportError as e:  # pragma: no cover
                raise TranslateError(f"缺 manga18_ocr.py（本地 OCR 引擎）：{e}") from e
            if not ocr.have_engine():
                raise TranslateError(
                    "本地 OCR 引擎还没装。装一次以后就能离线识别：\n"
                    "  .venv/Scripts/python.exe -m pip install "
                    "-i https://pypi.tuna.tsinghua.edu.cn/simple rapidocr-onnxruntime\n"
                    "（直连 PyPI 会反复断流，务必带国内镜像）\n"
                    "装完这个引擎就不花 API 钱了；只想用视觉模型的话去掉 --engine ocr。")
            o = ocr.OcrOptions(
                lang=opt.ocr_lang or "auto", rec_model=opt.ocr_rec_model or "",
                slice_h=int(opt.ocr_slice_h), slice_overlap=int(opt.ocr_slice_overlap),
                text_score=float(opt.ocr_min_score), min_chars=int(opt.ocr_min_chars),
                gap_ratio=float(opt.ocr_gap_ratio),
                drop_watermark=bool(opt.ocr_drop_watermark),
                extra_watermarks=opt.ocr_extra_watermarks or "")
            self.log(f"OCR 引擎：RapidOCR（语种 {o.lang}，切片 {o.slice_h}px/"
                     f"重叠 {o.slice_overlap}px）")
            eng = ocr.OcrEngine(o, log=self.log)
            eng.warmup("" if o.lang == "auto" else o.lang)     # 先加载模型，别让第一页背这个时间
            self._ocr = eng
            return eng

    def _paddle_engine(self, opt: TranslateOptions):
        """PaddleOCR-VL 在线识别。和本地引擎的区别全在 `manga18_paddleocr` 里。"""
        if self._paddle is not None:
            return self._paddle
        with self._init_lock:
            if self._paddle is not None:
                return self._paddle
            try:
                import manga18_paddleocr as pd
            except ImportError as e:  # pragma: no cover
                raise TranslateError(f"缺 manga18_paddleocr.py（PaddleOCR-VL 引擎）：{e}") from e
            o = pd.PaddleOptions(
                token=opt.paddle_token or "",
                model=opt.paddle_model or pd.DEFAULT_MODEL,
                base_url=opt.paddle_base or pd.JOB_URL,
                ocr_image_blocks=bool(opt.paddle_image_blocks),
                timeout=float(opt.paddle_timeout),
                max_wait=float(opt.paddle_wait),
                # 水印/最短字数这两个开关跟「用哪个识别器」无关，共用一套
                drop_watermark=bool(opt.ocr_drop_watermark),
                extra_watermarks=opt.ocr_extra_watermarks or "",
                min_chars=int(opt.ocr_min_chars),
                proxy=self.cfg.proxy or "")
            eng = pd.PaddleEngine(o, log=self.log)
            eng.check_token()          # 缺 token 当场报人话，别等第一页跑一半才 401
            self.log(f"OCR 引擎：PaddleOCR-VL（模型 {o.model}，在线服务，"
                     f"单页最长等 {o.max_wait:.0f}s）")
            self._paddle = eng
            return eng

    def _ppocr_engine(self, opt: TranslateOptions):
        """PP-OCRv6 在线识别（行级框）。和 paddle 同一个服务、同一个 token，
        区别在于任务类型是 ocr（行级）而不是 doc_parsing（版面区域）。"""
        if self._ppocr is not None:
            return self._ppocr
        with self._init_lock:
            if self._ppocr is not None:
                return self._ppocr
            try:
                import manga18_ppocr as pp
            except ImportError as e:  # pragma: no cover
                raise TranslateError(f"缺 manga18_ppocr.py（PP-OCRv6 引擎）：{e}") from e
            o = pp.PpOcrOptions(
                token=opt.paddle_token or "",          # 与 paddle 共用 token
                model=opt.ppocr_model or pp.DEFAULT_MODEL,
                base_url=opt.paddle_base or pp.JOB_URL,
                timeout=float(opt.paddle_timeout),
                max_wait=float(opt.paddle_wait),
                min_score=float(opt.ocr_min_score),
                # 水印/最短字数/聚合几何这几个开关跟「用哪个识别器」无关，共用一套
                drop_watermark=bool(opt.ocr_drop_watermark),
                extra_watermarks=opt.ocr_extra_watermarks or "",
                min_chars=int(opt.ocr_min_chars),
                gap_ratio=float(opt.ocr_gap_ratio),
                proxy=self.cfg.proxy or "")
            eng = pp.PpOcrEngine(o, log=self.log)
            eng.check_token()
            self.log(f"OCR 引擎：PP-OCRv6（模型 {o.model}，在线服务，"
                     f"单页最长等 {o.max_wait:.0f}s）")
            self._ppocr = eng
            return eng

    def _umi_engine(self, opt: TranslateOptions):
        """Umi-OCR 本机 HTTP 服务（行级框）。

        注意它和上面两个在线引擎的失败模式是反的：paddle/ppocr 挂掉是「网络或
        令牌」，umi 挂掉几乎总是「Umi-OCR 没启动 / 没开 HTTP 服务」。所以这里
        建引擎时就先探一次活，把「怎么启动」直接写进错误消息里，而不是等用户
        看到一屏 URLError 栈。
        """
        if self._umi is not None:
            return self._umi
        with self._init_lock:
            if self._umi is not None:
                return self._umi
            try:
                import manga18_umi as um
            except ImportError as e:  # pragma: no cover
                raise TranslateError(f"缺 manga18_umi.py（Umi-OCR 引擎）：{e}") from e
            o = um.UmiOptions(
                url=opt.umi_url or um.DEFAULT_URL,
                language=opt.umi_lang or "",
                options_json=opt.umi_options or "",
                slice_h=int(opt.umi_slice_h),
                slice_overlap=int(opt.ocr_slice_overlap),
                min_score=float(opt.ocr_min_score),
                # 水印/最短字数/聚合几何这几个开关跟「用哪个识别器」无关，共用一套
                drop_watermark=bool(opt.ocr_drop_watermark),
                extra_watermarks=opt.ocr_extra_watermarks or "",
                min_chars=int(opt.ocr_min_chars),
                gap_ratio=float(opt.ocr_gap_ratio),
                proxy=self.cfg.proxy or "")
            eng = um.UmiEngine(o, log=self.log)
            eng.check_health()          # 服务没起来当场给人话，别等第一页白跑
            # 措辞写清楚「不切片」而不是「切片 0px」—— 后者看着像参数没生效，
            # 而且不切片是**默认且推荐**的设置（实测成块更多、请求少 4 倍）。
            shape = f"切片 {o.slice_h}px" if o.slices_enabled() else "整页送（不切片）"
            self.log(f"OCR 引擎：Umi-OCR（{o.url}，本机服务，{shape}）")
            self._umi = eng
            return eng

    def _local_engine(self, opt: TranslateOptions):
        """本地汉化服务（manga-ocr）：识别 + 离线翻译 + 回填一条龙。

        它和上面几个引擎的差别是**译文不用我们操心** —— 服务端已经把中文一起
        给了，所以下游不走免费翻译链（见 `_ask_page_local`）。

        失败模式同 umi：服务是个要用户自己启动的本机进程。所以建引擎时先探活，
        把启动步骤写进错误消息，而不是让用户对着一屏 URLError 猜。
        """
        if self._local is not None:
            return self._local
        with self._init_lock:
            if self._local is not None:
                return self._local
            try:
                import manga_ocr_bridge as bridge
            except ImportError as e:  # pragma: no cover
                raise TranslateError(
                    f"缺 manga_ocr_bridge.py（本地汉化服务引擎）：{e}") from e
            o = bridge.LocalOptions(
                url=opt.local_url or bridge.DEFAULT_URL,
                timeout=float(opt.local_timeout or bridge.DEFAULT_TIMEOUT),
                hq=bool(opt.local_hq or (opt.use_llm and opt.llm_hq)),
                hq_translate=not (opt.use_llm and opt.llm_hq),
                max_wait=float(opt.local_hq_wait or bridge.DEFAULT_MAX_WAIT),
                auth=opt.local_auth or "",
                ocr_lang=opt.ocr_lang or "")
            eng = bridge.LocalEngine(o, log=self.log)
            info = eng.check()          # 服务没起来当场给人话
            mode = "极致精度（VLM 逐气泡）" if o.hq else "标准"
            self.log(f"汉化引擎：manga-ocr 本地服务（{o.normalized_url()}，{mode}）")
            self.log(f"  {info}")
            self._local = eng
            return eng

    def _v3_engine(self, opt: TranslateOptions):
        """v3.2 流水线引擎（检测 + 双 OCR + 字形擦除 + 排版），惰性加载。

        模型/依赖不齐时抛 TranslateError（带下载命令），由调用方决定是否走
        engine_fallback 退回常规引擎。
        """
        if self._v3 is not None:
            return self._v3
        with self._init_lock:
            if self._v3 is not None:
                return self._v3
            try:
                import manga_v3
            except ImportError as e:  # pragma: no cover
                raise TranslateError(f"缺 manga_v3.py（v3.2 流水线引擎）：{e}") from e
            vo = manga_v3.V3Options(
                model_dir=opt.v3_model_dir or "",
                use_sam=bool(opt.v3_sam),
                use_lama=bool(opt.v3_lama),
                use_ft=bool(opt.v3_ft),
                translate_sfx=bool(opt.render.translate_sfx),
                font_path=opt.fonts_path or "",
            )
            eng = manga_v3.V3Engine(vo, log=self.log)
            try:
                summary = eng.check()
            except manga_v3.V3Error as e:
                raise TranslateError(str(e)) from e
            self.log(f"流水线引擎：v3.2 · {summary}")
            self._v3 = eng
            return eng

    @staticmethod
    def _local_llm_reachable(base: str, timeout: float = 1.2) -> bool:
        """本机 LLM 服务是否在监听（只做 TCP 连接探测，不发推理请求）。

        v3 的 auto 后端不能只看「配置里有 base/model」就选 llm：线上常见
        MANGA_LLM_PROVIDER=ollama 但 Ollama 服务没起，选了 llm 会让整话在
        第一页才失败。本机地址先探一下端口，不可用就自动退回 NLLB/免费链。
        """
        try:
            p = urllib.parse.urlsplit(base)
            host = p.hostname or ""
            port = p.port or (443 if p.scheme == "https" else 80)
            if not host:
                return False
            with socket.create_connection((host, int(port)), timeout=timeout):
                return True
        except Exception:  # noqa: BLE001
            return False

    def _v3_tri_dir(self, opt: TranslateOptions) -> Path:
        """Tri-1.8B 模型目录（与 _v3_translator / _mt_engine 用同一规则）。"""
        import manga_v3
        if opt.v3_model_dir:
            return Path(opt.v3_model_dir) / manga_v3.TRI_REL
        return manga_v3.resolve_model_dir() / manga_v3.TRI_REL

    def _v3_tri_translator(self, opt: TranslateOptions):
        """全局只构造/加载一次 Tri-1.8B，避免每页重载 7GB 模型。"""
        if self._v3_tri is not None:
            return self._v3_tri
        with self._v3_tri_lock:
            if self._v3_tri is None:
                import manga_v3
                tr = manga_v3.TriTranslator(
                    str(self._v3_tri_dir(opt)) if opt.v3_model_dir else "",
                    glossary=opt.llm_glossary or "", log=self.log)
                if not (tr.dir / "config.json").is_file():
                    raise TranslateError(
                        f"v3 翻译后端选了 Tri-1.8B，但模型不在 {tr.dir}。\n"
                        "  要么运行 python3 src/manga_v3.py download tri，"
                        "要么把翻译后端改成 auto / llm / localmt / free")
                self._v3_tri = tr
                if self._mt is None:
                    self._mt = tr        # 收尾 flush/summary 复用同一个实例
                self.log("v3 翻译后端：Tri-1.8B（参考方案原模型，CPU bf16）")
        return self._v3_tri

    def _v3_translate_backend(self, opt: TranslateOptions) -> str:
        """v3 的翻译后端。auto = LLM → Tri-1.8B（有模型，参考方案）→ NLLB → 免费链。

        参考流水线的高准确率来自 Tri-1.8B；线上已下载 tri18b 时必须优先用它，
        不能因为装了离线 NLLB 就静默换成 NLLB。auto 只选一次并缓存。
        """
        want = (opt.v3_translate or "auto").strip().lower()
        if want in ("llm", "localmt", "free", "tri"):
            return want
        cached = self._v3_auto_backend
        if cached:
            return cached
        with self._v3_auto_lock:
            if self._v3_auto_backend:
                return self._v3_auto_backend
            backend = "free"
            try:
                import manga_llm
                cfg = manga_llm.load_config(
                    {"provider": opt.llm_provider, "base": opt.llm_base,
                     "key": opt.llm_key, "model": opt.llm_model,
                     "proxy": self.cfg.proxy},
                    provider=opt.llm_provider)
                if cfg.base and cfg.model and (cfg.key or cfg.is_local):
                    if cfg.is_local and not self._local_llm_reachable(cfg.base):
                        self.log(f"  · v3 自动翻译：本机大模型 {cfg.base} 未监听，"
                                 f"跳过 LLM，改用本机 Tri / NLLB / 免费翻译链")
                    else:
                        backend = "llm"
            except Exception as e:  # noqa: BLE001
                self.log(f"  · v3 自动翻译：读取大模型配置失败（{type(e).__name__}: {e}）")
            if backend not in ("llm", "tri"):
                try:
                    if (self._v3_tri_dir(opt) / "config.json").is_file():
                        backend = "tri"
                except Exception:  # noqa: BLE001
                    pass
            if backend not in ("llm", "tri"):
                try:
                    import manga18_local_translate as lt
                    if lt.have_engine():
                        backend = "localmt"
                except Exception:  # noqa: BLE001
                    pass
            self._v3_auto_backend = backend
            return backend

    def _v3_translator(self, opt: TranslateOptions, backend: str):
        """按后端返回 translate(texts, src) -> list[str] 的可调用对象。"""
        if backend == "tri":
            return self._v3_tri_translator(opt)
        mt = self._mt_engine(opt, force=backend)
        return mt

    def _v3_render_page(self, path: Path, blocks: Sequence[Block],
                        opt: TranslateOptions, dst: Path) -> Path:
        """用 v3 流水线自己的擦除 + 排版出图（SAM 字形 mask / LaMa / Noto 排版）。"""
        eng = self._v3_engine(opt)
        items = []
        for b in blocks:
            if not b.zh:
                continue
            cls = "text_free" if b.kind == "stroke" else "bubble"
            items.append({"box": list(b.box), "cls": cls, "ko": b.text, "zh": b.zh,
                          "score": float(getattr(b, "score", 0.0) or 0.0),
                          "rect": list(b.rect) if getattr(b, "rect", None) else None,
                          "rect3_used": bool(getattr(b, "rect3_used", False))})
        if not items:
            # 没有译文：原图直接复制一份，别让输出目录缺页
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(path.read_bytes())
            return dst
        return eng.render_page(path, items, dst)

    def _fonts_lazy(self, opt: TranslateOptions):
        """兜底字体：只在「本该服务端出图、结果没出成」时才加载。

        `--local-render service` 那条路本来不需要本地字体，所以调用方可以不传
        fonts。但服务中途挂了、或者某一页失败降级到了本地 OCR，就还得自己画 ——
        这时候再去加载，而不是让整页直接报「没加载字体」。
        """
        if self._fonts_cache is not None:
            return self._fonts_cache
        with self._init_lock:
            if self._fonts_cache is None:
                self._fonts_cache = FontBook(find_cjk_font(opt.fonts_path))
                self.log(f"嵌字字体（兜底）：{self._fonts_cache.path}")
        return self._fonts_cache

    def _mt_engine(self, opt: TranslateOptions, force: Optional[str] = None):
        """翻译引擎。force 用于 v3 流水线按 v3_translate 指定后端（llm/localmt/...），
        其余引擎传 None，按 opt.engine 分派（保持原行为）。"""
        if self._mt is not None:
            return self._mt
        with self._init_lock:
            if self._mt is not None:
                return self._mt
            kind = (force or opt.engine or "").lower()
            # v3 的兜底/常规识别路径（非韩文页、缺模型时退回 RapidOCR 等）也要用
            # v3_translate 选定的翻译后端，不能掉进免费接口链
            if kind in ("v3", "v3.2", "v32", "pipeline3"):
                kind = self._v3_translate_backend(opt)
                if kind == "tri":
                    tri = self._v3_tri_translator(opt)
                    self._mt = tri
                    return tri
            # localmt：识别与翻译都在本机，不连任何在线翻译接口
            if kind == "localmt":
                try:
                    import manga18_local_translate as lt
                except ImportError as e:  # pragma: no cover
                    raise TranslateError(f"缺 manga18_local_translate.py（离线翻译引擎）：{e}") from e
                tr = lt.LocalTranslator(log=self.log)
                self.log("离线翻译引擎：NLLB-200 ONNX（本机推理，不联网）")
                self._mt = tr
                return tr
            # llm：本地 OCR 认字 + 大模型翻文本（云端 API 或本机 vLLM/Ollama）
            if kind == "llm":
                try:
                    import manga_llm
                except ImportError as e:  # pragma: no cover
                    raise TranslateError(f"缺 manga_llm.py（大模型翻译引擎）：{e}") from e
                cfg = manga_llm.load_config(
                    {"provider": opt.llm_provider, "base": opt.llm_base,
                     "key": opt.llm_key, "model": opt.llm_model,
                     "temperature": opt.llm_temperature, "batch": opt.llm_batch,
                     "glossary": opt.llm_glossary, "context_lines": opt.llm_context,
                     "proxy": self.cfg.proxy},
                    provider=opt.llm_provider)
                if not cfg.base or not cfg.model:
                    raise TranslateError(
                        "大模型引擎还没配好：需要「服务商 / 接口地址 / 模型」三项。\n"
                        "  界面：设置 → 大模型；命令行：--llm-provider deepseek --llm-key sk-xxx\n\n"
                        + manga_llm.describe_providers())
                client = manga_llm.LLMClient(cfg, log=self.log)
                client.check()
                tr = manga_llm.LLMTranslator(cfg, log=self.log, client=client)
                gl = len(tr.glossary)
                self.log(f"大模型翻译：{cfg.model} @ {cfg.base}"
                         + (f" · 术语 {gl} 条" if gl else "")
                         + (" · 本机模型" if cfg.is_local else ""))
                self._mt = tr
                return tr
            try:
                import manga18_freetrans as mt
            except ImportError as e:  # pragma: no cover
                raise TranslateError(f"缺 manga18_freetrans.py（免费翻译链）：{e}") from e
            o = mt.MtOptions(
                providers=mt.parse_providers(opt.mt_providers),
                target=opt.mt_target or "zh-CN",
                timeout=float(opt.mt_timeout),
                proxy=self.cfg.proxy,
                glossary=mt.load_glossary(opt.mt_glossary))
            if opt.mt_lingva_instance:
                o.lingva_instance = opt.mt_lingva_instance
            if opt.mt_libre_instance:
                o.libretranslate_instance = opt.mt_libre_instance
            tr = mt.FreeTranslator(o, log=self.log)
            if opt.mt_probe:
                self.log("探测免费翻译接口（每个试一句 hello）：")
                usable = []
                for name, good, detail in tr.probe("auto"):
                    self.log(f"  {'√' if good else '×'} {name:<15}{detail[:60]}")
                    if good:
                        usable.append(name)
                if not usable:
                    raise TranslateError(
                        "所有免费翻译接口都不通。国内环境建议先确认网络；"
                        "要彻底离线可以自己起一个 LibreTranslate：\n"
                        "  docker run -p 5000:5000 libretranslate/libretranslate\n"
                        "  然后加参数 --mt libretranslate "
                        "--libre-instance http://127.0.0.1:5000")
                self.log(f"  实际使用顺序：{' > '.join(usable)}")
            self._probed = True
            self._mt = tr
            return tr

    def _local_ocr_available(self) -> bool:
        """本机 RapidOCR 是否可用（只探一次）。

        CPU webapp 镜像刻意不装 rapidocr/onnxruntime（省 ~250MB），识别
        交给 ocr 服务。这时 localmt/ocr/llm 的「本机识别」路线走不通，
        需要自动改走 ocr 服务，而不是整话失败。
        """
        if not self._local_ocr_checked:
            try:
                import manga18_ocr as ocr
                self._local_ocr_ok = bool(ocr.have_engine())
            except Exception:  # noqa: BLE001
                self._local_ocr_ok = False
            self._local_ocr_checked = True
        return self._local_ocr_ok

    def _ask_page(self, path: Path, opt: TranslateOptions) -> Tuple[str, List[Block], int]:
        """翻译一页。按引擎分派。"""
        if opt.use_v3:
            return self._ask_page_v3(path, opt)
        if opt.use_local:
            return self._ask_page_local(path, opt)
        if opt.use_paddle:
            return self._ask_page_paddle(path, opt)
        if opt.use_ppocr:
            return self._ask_page_ppocr(path, opt)
        if opt.use_umi:
            return self._ask_page_umi(path, opt)
        if opt.use_llm and opt.llm_hq:
            # 最高准确率档：服务端漫画 VLM 逐气泡识别原文，LLM 只管翻译。
            return self._ask_page_llm_hq(path, opt)
        if opt.use_ocr or opt.use_localmt or opt.use_llm:
            # 三条路共用「识别 → 翻译」链，翻译在 _mt_engine 里按引擎切换。
            # 本机没装 RapidOCR（CPU 镜像）时改走 ocr 服务：不预先探活
            # （服务忙时 /health 会排队超时，误判成不可用），交给
            # _ask_page_local / _ask_page_llm_hq 自己探活并给人话错误。
            if not self._local_ocr_available():
                if opt.use_llm:
                    return self._ask_page_llm_hq(path, opt)
                return self._ask_page_local(path, opt)
            return self._ask_page_ocr(path, opt)
        return self._ask_page_vision(path, opt)

    # -- v3.2 流水线（engine=v3）------------------------------------------
    def _ask_page_v3(self, path: Path, opt: TranslateOptions) -> Tuple[str, List[Block], int]:
        """v3.2 整页流水线：RT-DETR 检测 → DBNet 行分割 → Qota/Manga-ft 双 OCR
        → 站点翻译链（LLM/NLLB/免费/Tri）→ 返回 Block（kind 标 stroke/bubble）。

        擦除与排版不在这里做：`translate_folder` 会按 `opt.v3_render` 决定用
        流水线的字形级擦除还是本项目渲染器（缓存命中的页也能走同一条出图路径）。
        模型缺失/依赖不全且开了 engine_fallback 时退回常规引擎，不让整话失败。
        """
        try:
            eng = self._v3_engine(opt)
        except Exception as e:  # noqa: BLE001
            if not opt.engine_fallback:
                raise
            self.log(f"  · v3.2 流水线不可用（{type(e).__name__}: "
                     f"{str(e).splitlines()[0]}），退回常规引擎")
            return self._ask_page_fallback(path, opt)

        try:
            items = eng.read_page(path)
        except Exception as e:  # noqa: BLE001
            if not opt.engine_fallback:
                raise TranslateError(f"v3 识别这一页失败：{type(e).__name__}: {e}") from e
            self.log(f"  · {path.name}：v3 识别失败（{type(e).__name__}: {e}），"
                     f"本页退回常规引擎")
            return self._ask_page_fallback(path, opt)

        if not items:
            return "ko", [], 1

        # v3 的 OCR 是韩文专用（Qota / Manga-ft）：整页几乎认不出韩文（或只有零星
        # 韩文拟声词、正文全是英/西语）时，交给常规多语种引擎识别，翻译仍按
        # v3_translate 走，别把整页白白漏掉。本站源图常是英文译本 + 韩文拟声词。
        try:
            import manga_v3 as _v3m
            # 与参考方案 stage4 同粒度：先按检测框合并多行再判韩文有效性，
            # 不能按单行统计——「응?」「뭐?」这类 1 音节短行会被误判成噪声，
            # 把整页正常韩文误踢回常规引擎
            _groups: Dict[Tuple[int, ...], List[str]] = {}
            for it in items:
                _key = tuple(int(v) for v in (it.get("box") or (0, 0, 1, 1)))
                _groups.setdefault(_key, []).append(str(it.get("ko") or ""))
            _joined = [" ".join(v).strip() for v in _groups.values()]
            valid = sum(1 for k in _joined if _v3m.valid_korean(k))
            boxes_n = len(_joined)
        except Exception:  # noqa: BLE001
            valid, boxes_n = len(items), len(items)
        if opt.engine_fallback and (valid == 0
                                    or (boxes_n >= 4 and valid < 0.35 * boxes_n)):
            self.log(f"  · {path.name}：v3 识别韩文占比过低（{valid}/{boxes_n} 框），"
                     f"本页改用常规引擎")
            return self._ask_page_fallback(path, opt)

        backend = self._v3_translate_backend(opt)
        try:
            tr = self._v3_translator(opt, backend)
        except Exception as e:  # noqa: BLE001
            raise TranslateError(f"v3 翻译后端 {backend} 不可用：{e}") from e

        try:
            done, skipped = eng.translate_items(
                items, tr.translate, src="ko",
                translate_sfx=bool(opt.render.translate_sfx),
                retry_fn=getattr(tr, "translate_simple", None))
        except Exception as e:  # noqa: BLE001
            raise TranslateError(f"v3 翻译失败（后端 {backend}）：{type(e).__name__}: {e}") from e

        blocks: List[Block] = []
        for it in done:
            rect = it.get("rect")
            blocks.append(Block(box=tuple(it["box"]), text=it["ko"], zh=it["zh"],
                                kind=("stroke" if it["cls"] == "text_free" else "bubble"),
                                score=float(it.get("score") or 0.0),
                                rect=tuple(rect) if rect else None,
                                rect3_used=bool(it.get("rect3_used"))))
        if skipped:
            self.log(f"  · {path.name}[v3]：识别 {len(items)} 行 → {len(blocks)} 条译文，"
                     f"跳过 {len(skipped)} 条（"
                     + "、".join(sorted({s["reason"] for s in skipped})) + "）")
        else:
            self.log(f"  · {path.name}[v3]：识别 {len(items)} 行 → {len(blocks)} 条译文")
        return "ko", blocks, 1

    def _ask_page_fallback(self, path: Path, opt: TranslateOptions) -> Tuple[str, List[Block], int]:
        """v3 不可用时的兜底：按环境选本机 OCR / 外部 ocr 服务 / LLM。"""
        if opt.use_llm:
            return self._ask_page_llm_hq(path, opt)
        if self._local_ocr_available():
            return self._ask_page_ocr(path, opt)
        return self._ask_page_local(path, opt)

    def _ask_page_ocr(self, path: Path, opt: TranslateOptions) -> Tuple[str, List[Block], int]:
        return self._ask_page_recognized(path, opt, self._ocr_engine(opt), "RapidOCR")

    def _ask_page_llm_hq(self, path: Path, opt: TranslateOptions) -> Tuple[str, List[Block], int]:
        """最高准确率档：服务端漫画 VLM 逐气泡识别原文，再用大模型翻译。

        和 `_ask_page_local` 的区别：那里译文是服务端离线模型给的（NLLB，敬语
        常翻错）；这里让 HQ 只回原文（`translate=0`），译文交给更强的 LLM。
        框和字来自 VLM，译文来自 LLM —— 两边都用各自最强的。
        """
        try:
            eng = self._local_engine(opt)
        except Exception as e:  # noqa: BLE001
            if not opt.engine_fallback:
                raise
            self.log(f"  · VLM 服务不可用（{type(e).__name__}: "
                     f"{str(e).splitlines()[0]}），退回本地 RapidOCR + LLM")
            return self._ask_page_ocr(path, opt)

        try:
            data = path.read_bytes()
            lang, rows, n_slices, _img = eng.read_page_bytes(
                data, path.name, keep_sfx=opt.render.translate_sfx,
                size=_image_size(data), want_image=False)
        except Exception as e:  # noqa: BLE001
            if not opt.engine_fallback:
                raise TranslateError(f"VLM 识别这一页失败：{type(e).__name__}: {e}") from e
            self.log(f"  · {path.name}：VLM 失败（{type(e).__name__}），退回 RapidOCR + LLM")
            return self._ask_page_ocr(path, opt)

        if lang.startswith("zh"):
            return lang, [], n_slices
        if not rows:
            return lang, [], n_slices

        # rows: (box, text, zh="")；把原文装进 Block，译文交给 LLM
        obls = [Block(box=b, text=t, zh="") for b, t, _ in rows]
        return self._ask_recognized_result(path, opt, lang, obls, n_slices, "VLM+LLM")

    def _ask_page_paddle(self, path: Path, opt: TranslateOptions) -> Tuple[str, List[Block], int]:
        """PaddleOCR-VL 为主、本地 RapidOCR 兜底的混合识别。见 `_ask_page_hybrid`。"""
        return self._ask_page_hybrid(
            path, opt, name="PaddleOCR-VL", tag="paddle",
            engine_getter=lambda: self._paddle_engine(opt))

    def _ask_page_ppocr(self, path: Path, opt: TranslateOptions) -> Tuple[str, List[Block], int]:
        """PP-OCRv6 为主、本地 RapidOCR 兜底的混合识别。

        PP-OCRv6 给的是**行级框**（和本地引擎同粒度），覆盖面理论上比 PaddleOCR-VL
        那个"版面理解"管线宽（不会因为整格是画面就整页归零），但仍是在线服务，
        该有的兜底一样要有。见 `_ask_page_hybrid`。
        """
        return self._ask_page_hybrid(
            path, opt, name="PP-OCRv6", tag="ppocr",
            engine_getter=lambda: self._ppocr_engine(opt))

    def _ask_page_umi(self, path: Path, opt: TranslateOptions) -> Tuple[str, List[Block], int]:
        """Umi-OCR 为主、本地 RapidOCR 兜底的混合识别。

        它虽在**本机**，但"本机"不等于"一定可用"：Umi-OCR 是个要用户先启动的
        独立进程，没起来 / 没开 HTTP 服务就整个用不了。所以它和两个在线引擎共用
        同一条兜底路径（见 `_ask_page_hybrid`），失败模式下整章降级到 RapidOCR。
        """
        return self._ask_page_hybrid(
            path, opt, name="Umi-OCR", tag="umi",
            engine_getter=lambda: self._umi_engine(opt))

    def _ask_page_local(self, path: Path, opt: TranslateOptions) -> Tuple[str, List[Block], int]:
        """本地汉化服务（manga-ocr）：一页的识别 + 翻译一次拿全。

        和 `_ask_page_recognized` 的区别只有一点：**译文也是服务端给的**。
        所以这里不碰免费翻译链，直接把 zh 塞进 Block 交给渲染层 —— 下游
        （抹字、嵌字、缓存、TXT/JSON）认的只有 Block，一个字都不用改。
        """
        if self._local_disabled:
            # 本章前面已经判定服务不可用，剩下的页别再一页一页地等超时。
            # 本机也没装 RapidOCR（CPU 镜像）时，直接给出真实原因，
            # 而不是掉进 _ask_page_ocr 报「本地 OCR 引擎还没装」误导人。
            if self._local_ocr_available():
                return self._ask_page_ocr(path, opt)
            raise TranslateError(
                "ocr 服务不可用，且本机没装 RapidOCR。\n"
                "  请确认 ocr 容器在跑（docker ps | grep manga-ocr），\n"
                "  且 MANGA_OCR_URL 指向它（CPU 镜像默认 http://ocr:8000）。")

        try:
            eng = self._local_engine(opt)
        except Exception as e:  # noqa: BLE001
            if not opt.engine_fallback:
                raise
            self._local_disabled = True
            self.log(f"  · 本地汉化服务不可用（{type(e).__name__}: {str(e).splitlines()[0]}）")
            if self._local_ocr_available():
                self.log("    本章改用本地 RapidOCR 识别 + 免费翻译接口兜底")
                return self._ask_page_ocr(path, opt)
            raise TranslateError(
                "ocr 服务连不上，且本机没装 RapidOCR。\n"
                "  请确认 ocr 容器在跑（docker ps | grep manga-ocr），\n"
                "  且 MANGA_OCR_URL 指向它（CPU 镜像默认 http://ocr:8000）。") from e

        try:
            data = path.read_bytes()
            size = _image_size(data)
            lang, rows, n_slices, img = eng.read_page_bytes(
                data, path.name, keep_sfx=opt.render.translate_sfx, size=size,
                want_image=opt.service_render)
        except Exception as e:  # noqa: BLE001
            # 单页失败不整章放弃：重试一次，还不行就这一页留白（原图不动）
            self.log(f"  · {path.name}：服务处理失败（{type(e).__name__}: "
                     f"{str(e).splitlines()[0]}），重试一次")
            try:
                data = path.read_bytes()
                lang, rows, n_slices, img = eng.read_page_bytes(
                    data, path.name, keep_sfx=opt.render.translate_sfx,
                    size=_image_size(data), want_image=opt.service_render)
            except Exception as e2:  # noqa: BLE001
                raise TranslateError(
                    f"本地汉化服务处理这一页失败：{type(e2).__name__}: {e2}") from e2

        if img and opt.service_render:
            # 服务端已经出好图了，渲染阶段直接落盘，不用我们重画
            with self._init_lock:
                self._svc_img[path] = img

        if lang.startswith("zh"):
            # 本来就是中文：不翻也不嵌，免得把好好的中文又"翻"一遍
            return lang, [], n_slices
        if not rows:
            return lang, [], n_slices

        blocks = [Block(box=b, text=t, zh=z) for b, t, z in rows if z]
        return lang, blocks, n_slices

    def _ask_page_hybrid(self, path: Path, opt: TranslateOptions, name: str,
                         tag: str, engine_getter) -> Tuple[str, List[Block], int]:
        """主力识别引擎的公共路径：主力识别 + 本地 OCR 兜底。

        三个引擎（paddle / ppocr / umi）只有「谁给的字和框」不同，兜底逻辑一模一样，
        所以合并到这里，别再各抄一份。它们的共同点是**都可能整体不可用**：
        paddle/ppocr 是网络和令牌，umi 是那个本机进程没启动。

        为什么要有兜底：paddle 走的是版面理解管线，整格是画面时**整页一个字都不给**
        （第 317 章 27 页里有 6 页如此）。没 token / 模块缺失 / 接口不通 / 服务没起来
        时更是整章不可用。两种情况都整章或整页降级到本地 RapidOCR —— 翻译和嵌字
        始终走我们自己的下游（`_ask_page_recognized`），主力引擎只负责「认字 + 给框」。
        """
        disabled_flag = f"_{tag}_disabled"
        if getattr(self, disabled_flag):
            return self._ask_page_recognized(path, opt, self._ocr_engine(opt),
                                             "RapidOCR(兜底)")
        try:
            eng = engine_getter()
        except Exception as e:
            # 缺模块，或没有/无效 token，或本机服务没起来 —— 这一章用不了主力引擎，
            # 整章改走本地 OCR。
            setattr(self, disabled_flag, True)
            self.log(f"  · {name} 不可用（{type(e).__name__}: {e}）；"
                     f"本任务改用本地 RapidOCR 识别")
            return self._ask_page_recognized(path, opt, self._ocr_engine(opt),
                                             "RapidOCR(兜底)")
        lang, obls, n = eng.read_blocks(path, keep_sfx=opt.render.translate_sfx)
        if not obls and opt.engine_fallback:
            self.log(f"  · {path.name}：{name} 这一页没给文字块，用 RapidOCR 补识别")
            try:
                return self._ask_page_recognized(path, opt, self._ocr_engine(opt),
                                                 "RapidOCR(兜底)")
            except Exception as e:
                self.log(f"    RapidOCR 兜底也失败（{type(e).__name__}: {e}），本页留白")
                return lang, [], n
        # 主力引擎这一页已经认过一遍了，把结果带下去，别再让它读第二次 ——
        # 在线引擎每页读一次就是一次任务提交，白读一次等于翻倍的等待时间。
        return self._ask_recognized_result(path, opt, lang, obls, n, name)

    def _ask_page_recognized(self, path: Path, opt: TranslateOptions, eng,
                             engine_name: str) -> Tuple[str, List[Block], int]:
        """识别 + 免费接口翻译。本地识别引擎共用这一条下游。

        和视觉引擎那条路的区别就在这一个函数里：下游（抹字、嵌字、缓存、
        TXT/JSON）全都只认 Block，所以一个字都不用改。
        """
        lang, obls, n_slices = eng.read_blocks(path, keep_sfx=opt.render.translate_sfx)
        return self._ask_recognized_result(path, opt, lang, obls, n_slices, engine_name)

    def _ask_recognized_result(self, path: Path, opt: TranslateOptions, lang: str,
                               obls: List[Block], n_slices: int,
                               engine_name: str) -> Tuple[str, List[Block], int]:
        """把「已经识别好的一页」（语种 + 块）接着翻译。识别与翻译分开的原因：

        在线引擎的 `read_blocks` 会**提交任务并等结果**，而 `_ask_page_hybrid` 为了
        判断「要不要兜底」必须先把这一页读完。若这里再读一遍，每页就提交两次任务
        （第 317 章实测 27 页提交 27 个任务，却按 54 次等待计时）。所以主力引擎的
        结果直接传进来复用，只有兜底/本地识别那条路才自己调 `read_blocks`。
        """
        if lang == "zh":
            # 本来就是中文：不翻也不嵌，免得把好好的中文又"翻"一遍
            return lang, [], n_slices
        if not obls:
            return lang, [], n_slices

        # MyMemory 这类接口不吃 auto，而我们已经从整页文字判出语种了，就明确告诉它
        src = lang if lang in ("en", "ko", "ja") else "auto"
        mt = self._mt_engine(opt)
        zh = mt.translate([b.text for b in obls], src)

        # 韩文译文保守修正：术语（선배→前辈、잠깐만→等等）+ 去乱码 + 合并重复。
        # 只对识别出的韩文页生效，英日页、视觉引擎路径都不受影响。
        if src == "ko":
            zh = [fix_korean_zh(ob.text, z) for ob, z in zip(obls, zh)]

        blocks: List[Block] = []
        no_zh = 0
        for ob, z in zip(obls, zh):
            if not z:
                no_zh += 1
                continue
            blocks.append(Block(box=ob.box, text=ob.text, zh=z, kind=ob.kind))
        if no_zh:
            self.log(f"  · {path.name}[{engine_name}]：{no_zh}/{len(obls)} 条没翻出来，"
                     f"这些留在原图上不嵌")
        return lang, blocks, n_slices

    def _ask_page_vision(self, path: Path, opt: TranslateOptions) -> Tuple[str, List[Block], int]:
        """调视觉模型翻一页，必要时切片。返回 (lang, blocks, 切片数)。"""
        if self.client is None:
            raise TranslateError(
                "当前是视觉引擎，需要先配好接口（--provider / --api-key）。\n"
                "想完全不花钱就用本地引擎：--engine ocr")
        data = path.read_bytes()

        # 尺寸优先用标准库从文件头读（不装 Pillow 也能工作），Pillow 只作为兜底
        size = image_size_from_bytes(data) or _pil_size(data) or (0, 0)
        w, h = size
        if not w or not h:
            self.log("  · 读不出图片尺寸，本页坐标无法换算，可能丢失译文。")

        plan = plan_slices(h, self.cfg.slice_max, self.cfg.slice_overlap) if h else [(0, 0)]
        slices: List[Tuple[Tuple[int, int], bytes, Tuple[int, int]]] = []
        if len(plan) == 1:
            slices.append((plan[0], data, size))
        else:
            cropped = self._crop_slices(data, plan)
            if cropped is None:
                self.log(f"  · 这一页高 {h}px，切片需要 Pillow（pip install pillow）；"
                         f"当前整张送，长条漫可能漏字。")
                slices.append((plan[0], data, size))     # 不切片时整页就是一段
            else:
                slices = cropped

        per_slice: List[Tuple[Tuple[int, int], List[Block]]] = []
        lang = ""
        for i, (seg, blob, (sw, sh)) in enumerate(slices):
            if self.stop_flag():
                break
            b64, mime = self._encode(blob, path)
            prompt = USER_PROMPT if len(slices) == 1 else USER_PROMPT_SLICE.format(
                i=i + 1, n=len(slices))
            text = self.client.ask(b64, mime, prompt)
            obj = parse_model_json(text)
            slice_lang, blocks = blocks_from_obj(obj, sw, sh, opt.render.translate_sfx)
            lang = lang or slice_lang
            # 切片内的 y 是相对该片的坐标，换算回整页
            top = seg[0]
            shifted = [Block(box=(b.box[0], b.box[1] + top, b.box[2], b.box[3] + top),
                             text=b.text, zh=b.zh, kind=b.kind) for b in blocks]
            per_slice.append((seg, shifted))

        if not per_slice:
            return lang, [], len(slices)
        merged = per_slice[0][1] if len(per_slice) == 1 else _merge_blocks(
            per_slice, self.cfg.slice_overlap)
        # 视觉模型直接出的译文也过一遍保守修正（术语 + 乱码 + 重复）。
        # 只在确实命中误译词时才替换，模型翻对的情况不会被动到。
        if lang == "ko" and merged:
            merged = [Block(box=b.box, text=b.text,
                            zh=fix_korean_zh(b.text, b.zh), kind=b.kind)
                      for b in merged]
        return lang, merged, len(slices)

    @staticmethod
    def _crop_slices(data: bytes, plan: Sequence[Tuple[int, int]]):
        """按切片计划裁剪。没有 Pillow 就返回 None，交给调用方降级。"""
        try:
            import io as _io
            from PIL import Image
            out = []
            with Image.open(_io.BytesIO(data)) as im:
                for seg in plan:
                    buf = _io.BytesIO()
                    crop = im.crop((0, seg[0], im.size[0], seg[1]))
                    if crop.mode not in ("RGB", "L"):
                        crop = crop.convert("RGB")
                    crop.save(buf, format="JPEG", quality=92)
                    out.append((seg, buf.getvalue(), crop.size))
            return out
        except Exception:  # noqa: BLE001
            return None

    def _encode(self, data: bytes, path: Path) -> Tuple[str, str]:
        """按需缩放后转 base64。缩放不影响结果，因为坐标是归一化的。"""
        try:
            from PIL import Image
            import io as _io
            with Image.open(_io.BytesIO(data)) as im:
                w, h = im.size
                if max(w, h) > self.cfg.max_side:
                    k = self.cfg.max_side / max(w, h)
                    im = im.convert("RGB").resize((max(1, int(w * k)), max(1, int(h * k))),
                                                  Image.LANCZOS)
                    buf = _io.BytesIO()
                    im.save(buf, format="JPEG", quality=88)
                    return base64.b64encode(buf.getvalue()).decode("ascii"), "image/jpeg"
                if im.mode not in ("RGB", "L"):
                    im = im.convert("RGB")
                    buf = _io.BytesIO()
                    im.save(buf, format="JPEG", quality=92)
                    return base64.b64encode(buf.getvalue()).decode("ascii"), "image/jpeg"
        except Exception:  # noqa: BLE001
            pass
        return base64.b64encode(data).decode("ascii"), mime_of(path)

    # -- 一个目录 ---------------------------------------------------------
    def translate_folder(self, folder: Path, opt: TranslateOptions,
                         fonts: Optional[FontBook] = None) -> ChapterReport:
        rep = ChapterReport(folder=folder)
        if not folder.is_dir():
            rep.error = f"不是目录：{folder}"
            return rep

        images = list_page_images(folder, exclude_out=False)
        if not images:
            rep.error = "目录里没有图片。"
            return rep

        pick = parse_page_range(opt.pages)
        if pick:
            images = [p for i, p in enumerate(images, 1) if pick(i)]
            if not images:
                rep.error = f"页码范围 {opt.pages!r} 没选中任何页。"
                return rep

        self.log(f"共 {len(images)} 页待处理"
                 + (f"（已按 --pages {opt.pages} 过滤）" if pick else ""))

        if opt.dry_run:
            self.log("预演模式：不会调用接口，也不会写文件。")
            rep.pages = [PageResult(index=i, file=p) for i, p in enumerate(images, 1)]
            return rep

        if (opt.want_overlay and fonts is None and not opt.service_render
                and not (opt.use_v3 and (opt.v3_render or "v3").lower() != "self")):
            raise TranslateError("嵌字模式需要加载中文字体，内部调用有误（fonts 未传入）。")

        self._cache: Dict[Path, TranslateCache] = {}
        cache = TranslateCache(folder)
        out_dir = folder / OUT_DIR_NAME
        if opt.want_overlay:
            out_dir.mkdir(parents=True, exist_ok=True)

        total = len(images)
        done = 0
        lock = threading.Lock()

        def work(idx: int, path: Path) -> PageResult:
            res = PageResult(index=idx, file=path)
            try:
                data = path.read_bytes()
                key = TranslateCache.key(data, self.cfg.model, opt.render.translate_sfx,
                                         opt.engine_tag)
                # 服务端出图的模式不吃缓存：缓存里只有文字块，没有那张成品图，
                # 命中缓存会让输出**悄悄**换回我们自己画的版本 —— 这类静默失效
                # 比多跑一遍服务更坑。
                cached = None if (opt.overwrite or opt.service_render) else cache.get(key)

                if cached:
                    res.lang = str(cached.get("lang") or "")
                    res.blocks = [_block_from_dict(d, *_image_size(data))
                                  for d in cached.get("blocks", [])]
                    res.from_cache = True
                else:
                    res.lang, res.blocks, res.slices = self._ask_page(path, opt)
                    # 立即落盘：每翻完一页就写缓存，中途停止/崩溃下次可续，不整话重来
                    with lock:
                        cache.put(key, res.lang, res.blocks, _image_size(data), sync=True)

                if opt.want_overlay:
                    svc = self._svc_img.pop(path, None) if opt.service_render else None
                    if svc:
                        # 服务端回填好的成品图，直接落盘
                        dst = out_dir / (path.stem + ".jpg")
                        dst.write_bytes(svc)
                        res.out = dst
                    else:
                        # v3 流水线：默认用它自己的字形级擦除（SAM/LaMa）+ 排版出图；
                        # 选 v3_render=self 或出图失败时退回本项目渲染器。
                        if opt.use_v3 and (opt.v3_render or "v3").lower() != "self":
                            try:
                                res.out = self._v3_render_page(
                                    path, res.blocks, opt, out_dir / path.name)
                            except Exception as e:  # noqa: BLE001
                                self.log(f"  · {path.name}：v3 擦除/排版失败"
                                         f"（{type(e).__name__}: {str(e).splitlines()[0]}），"
                                         f"改用内置渲染")
                                res.out = None
                        if res.out is None:
                            f = fonts
                            if f is None:
                                # 本该服务端出图却没出成（服务挂了 / 这页降级了），
                                # 这时才真需要本地字体
                                f = self._fonts_lazy(opt)
                            res.out = render_page(path, res.blocks, f,  # type: ignore[arg-type]
                                                  dst=out_dir / path.name, opt=opt.render,
                                                  log=self.log)
            except TranslateError as e:
                res.error = str(e)
            except Exception as e:  # noqa: BLE001
                res.error = f"未预期错误：{type(e).__name__}: {e}"
            return res

        if opt.jobs <= 1:
            for i, p in enumerate(images, 1):
                if self.stop_flag():
                    break
                self.log(f"  ({i}/{total}) {p.name}")
                rep.pages.append(work(i, p))
                done = i
                self.on_progress(done, total)
        else:
            with ThreadPoolExecutor(max_workers=opt.jobs) as pool:
                futs = {pool.submit(work, i, p): i for i, p in enumerate(images, 1)}
                for fut in as_completed(futs):
                    r = fut.result()
                    rep.pages.append(r)
                    done += 1
                    self.on_progress(done, total)

        rep.pages.sort(key=lambda r: r.index)
        cache.flush()
        if self._mt is not None:
            self._mt.flush()          # 免费翻译的缓存是跨章共用的，落一次盘
            self.log("  " + self._mt.summary())
        # 在线引擎的耗时全在网络等待上，而且单页差距极大（实测 0.5~223s），
        # 所以把总量报出来，用户才好判断要不要调大并发或超时。
        for eng, label in ((self._paddle, "PaddleOCR-VL"), (self._ppocr, "PP-OCRv6")):
            if eng is not None:
                self.log(f"  {label}：提交 {eng.jobs} 个任务，"
                         f"网络等待合计 {eng.seconds:.0f}s")
        if self._umi is not None:
            # Umi 是本机进程，没有"任务提交"这个概念，但它有切片 —— 长页会被切成
            # 好几段、每段一次请求，所以「请求次数」和「切片段数」分开报，
            # 慢的时候一眼能看出是切片太多还是本机引擎本身慢。
            self.log(f"  Umi-OCR：发出 {self._umi.calls} 次识别请求"
                     f"（共切片 {self._umi.slices} 段），等待合计 {self._umi.seconds:.0f}s")
        if self._local is not None:
            _s = self._local.summary()
            if _s:
                self.log(f"  {_s}")

        if opt.want_text:
            _write_text(folder, rep)
        if opt.want_json:
            _write_json(folder, rep)
        if opt.pack_cbz and opt.want_overlay:
            _pack_cbz(out_dir, folder)
        return rep


def _image_size(data: bytes) -> Tuple[int, int]:
    return image_size_from_bytes(data) or _pil_size(data) or (1000, 1000)


def _block_from_dict(d: dict, w: int, h: int) -> Block:
    box = _norm_box(d.get("box"), w, h) or (0, 0, 4, 4)
    rect = _norm_box(d.get("rect"), w, h) if d.get("rect") else None
    try:
        score = float(d.get("score") or 0.0)
    except (TypeError, ValueError):
        score = 0.0
    return Block(box=box, text=str(d.get("text") or ""),
                 zh=str(d.get("zh") or ""), kind=str(d.get("kind") or "bubble"),
                 score=score, rect=rect,
                 rect3_used=bool(d.get("rect3_used")))


def _write_text(folder: Path, rep: ChapterReport) -> None:
    lines: List[str] = [f"# {folder.name}", ""]
    for p in rep.pages:
        if p.error:
            lines.append(f"【第 {p.index} 页】[失败] {p.error}")
            lines.append("")
            continue
        if not p.blocks:
            lines.append(f"【第 {p.index} 页】（无文字，或本来就是中文）")
            lines.append("")
            continue
        lines.append(f"【第 {p.index} 页】  {p.file.name}"
                     + ("  [缓存]" if p.from_cache else ""))
        for b in p.blocks:
            tag = f"[{b.kind}] " if b.kind != "bubble" else ""
            lines.append(f"  {tag}{b.zh}")
        lines.append("")
    (folder / TEXT_NAME).write_text("\n".join(lines), encoding="utf-8")


def _write_json(folder: Path, rep: ChapterReport) -> None:
    obj = {
        "chapter": folder.name,
        "pages": [
            {"index": p.index, "file": p.file.name, "lang": p.lang,
             "error": p.error or None,
             "blocks": [{"box": list(b.box), "text": b.text, "zh": b.zh, "kind": b.kind}
                        for b in p.blocks]}
            for p in rep.pages
        ],
    }
    (folder / JSON_NAME).write_text(
        json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def _pack_cbz(src_dir: Path, chapter_dir: Path) -> Optional[Path]:
    files = sorted([p for p in src_dir.iterdir() if p.is_file() and p.suffix.lower() in IMG_EXTS],
                   key=page_sort_key)
    if not files:
        return None
    cbz = chapter_dir.parent / f"{chapter_dir.name} [中文].cbz"
    with zipfile.ZipFile(cbz, "w", zipfile.ZIP_STORED) as z:
        for i, p in enumerate(files, 1):
            z.write(p, arcname=f"{i:03d}{p.suffix.lower()}")
        try:
            z.writestr("ComicInfo.xml", dl._comic_info_xml(  # noqa: SLF001
                chapter_dir.parent.name, chapter_dir.name, "", len(files)))
        except Exception:  # noqa: BLE001
            pass
    return cbz


# --------------------------------------------------------------------------
# 离线自检
# --------------------------------------------------------------------------

def _raises_msg(fn, needle: str) -> bool:
    """调 fn，期望它抛出**内容里有 needle** 的异常（用来测错误消息本身）。"""
    try:
        fn()
    except Exception as e:  # noqa: BLE001
        return needle in str(e)
    return False


def _selftest() -> int:
    checks: List[Tuple[str, bool, object]] = []

    # 1) 模型输出解析：带围栏、带客套话、带尾逗号都要能救回来
    noisy = ('好的，我分析完了：\n```json\n{"lang":"en","blocks":['
             '{"box":[10,20,300,120],"text":"Hi","zh":"嗨"},'
             '{"box":[400,500,700,700],"text":"Bang","zh":"砰！","kind":"sfx"},]}\n```\n希望有帮助！')
    obj = parse_model_json(noisy)
    lang, blks = blocks_from_obj(obj, 1000, 1000)
    checks.append(("容错 JSON 解析", lang == "en" and len(blks) == 2, (lang, len(blks))))
    checks.append(("按上下顺序排序", blks[0].zh == "嗨" and blks[1].zh == "砰！", [b.zh for b in blks]))
    checks.append(("归一化坐标换算", blks[0].box == (10, 20, 300, 120), blks[0].box))

    # 2) 拟声词开关
    _l, b2 = blocks_from_obj(obj, 1000, 1000, translate_sfx=False)
    checks.append(("可关闭拟声词", len(b2) == 1 and b2[0].zh == "嗨", [b.zh for b in b2]))

    # 3) 本来就是中文 → 空 blocks
    zh = blocks_from_obj({"lang": "zh", "blocks": []}, 800, 1200)
    checks.append(("识别为中文时不产生条目", zh[0] == "zh" and zh[1] == [], zh))

    # 4) 像素坐标兜底：归一化不可能超过 1000，一旦超过就按像素理解
    _l3, b3 = blocks_from_obj({"lang": "ko", "blocks": [
        {"box": [0, 0, 1600, 1200], "text": "안녕", "zh": "你好"}]}, 800, 600)
    checks.append(("像素坐标自动识别并夹紧", bool(b3) and b3[0].box == (0, 0, 800, 600),
                   b3[0].box if b3 else None))
    _l3b, b3b = blocks_from_obj({"lang": "en", "blocks": [
        {"box": [0, 0, 1000, 1000], "text": "a", "zh": "甲"}]}, 500, 400)
    checks.append(("坐标恰好 1000 仍按归一化", bool(b3b) and b3b[0].box == (0, 0, 500, 400),
                   b3b[0].box if b3b else None))

    # 5) 越界坐标被夹紧、退化框被丢弃
    _l4, b4 = blocks_from_obj({"lang": "en", "blocks": [
        {"box": [-50, -50, 2000, 2000], "text": "a", "zh": "甲"},
        {"box": [100, 100, 101, 101], "text": "b", "zh": "乙"}]}, 640, 480)
    checks.append(("越界坐标夹紧 + 退化框丢弃", len(b4) == 1 and b4[0].box == (0, 0, 640, 480),
                   [b.box for b in b4]))

    # 6) 切片规划与去重
    segs = plan_slices(20000, 1600, 80)
    covered = all(segs[i + 1][0] == segs[i][1] - 80 for i in range(len(segs) - 1))
    checks.append(("长条漫切片连续且有重叠",
                   len(segs) > 5 and segs[0][0] == 0 and segs[-1][1] == 20000 and covered, segs[:3]))
    checks.append(("图不高时不切片", plan_slices(900, 1600, 80) == [(0, 900)],
                   plan_slices(900, 1600, 80)))

    # 接缝处的同一个气泡：两个片段各认出一次（包围框高度重合），必须合成一条
    per = [((0, 1600), [Block((0, 100, 100, 200), zh="上"),
                        Block((0, 1490, 100, 1600), zh="跨缝")]),
           ((1520, 3120), [Block((0, 1520, 100, 1620), zh="跨缝"),
                           Block((0, 2500, 100, 2600), zh="下")])]
    merged = _merge_blocks(per, overlap=80)
    checks.append(("接缝处气泡不重复也不丢失",
                   [b.zh for b in merged] == ["上", "跨缝", "下"], [b.zh for b in merged]))

    # 7) 页码范围
    pick = parse_page_range("1-3,7,10-")
    got = [i for i in range(1, 13) if pick(i)]  # type: ignore[misc]
    checks.append(("页码范围解析", got == [1, 2, 3, 7, 10, 11, 12], got))
    checks.append(("空范围表示全选", parse_page_range("") is None, None))

    # 8) 接口返回体解析（content 为数组的形态）
    raw = json.dumps({"choices": [{"message": {"content": [
        {"type": "text", "text": '{"lang":"ko","blocks":[]}'}]}}]}).encode()
    checks.append(("接口分段内容拼接", "blocks" in _extract_content(raw), None))

    # 9) CJK 换行：标点不落行首（需要 Pillow 提供字体与绘制）
    if _have_pillow():
        try:
            from PIL import Image, ImageDraw
            fb = FontBook(find_cjk_font())
            f = fb.get(20)
            d = ImageDraw.Draw(Image.new("L", (8, 8)))
            lines = wrap_text("他说，这件事没那么简单。", d, f, 60, 0)
            checks.append(("CJK 逐字换行", len(lines) > 1 and all(lines), lines))
            checks.append(("句号不出现在行首",
                           not any(ln[0] in "，。、？！" for ln in lines if ln), lines))
            checks.append(("字体按中文渲染（能拿到字号）", f.size == 20, f.size))
            # 孤字修正：最后一行不该只剩一个标点
            f2, _s2, l2 = layout_text("等等，什么？！", 126, 276, fb, min_size=12, max_size=96)
            checks.append(("不产生只含标点的末行",
                           not (len(l2) > 1 and len(l2[-1]) == 1
                                and l2[-1] in _LINE_HEAD_FORBIDDEN), l2))
            checks.append(("竖长窄框字号不被压小", f2.size >= 30, f2.size))
        except TranslateError as e:
            checks.append(("字体可用", False, str(e)))
    else:
        checks.append(("文字排版（需要 Pillow）", None, "Pillow 未安装"))
        checks.append(("字体可用", None, "Pillow 未安装"))

    # 10) 嵌字渲染：造一张白底黑字的图，验证原文被**真正擦除**（而不只是「画了新字」）
    if _have_pillow():
        import tempfile
        from PIL import Image, ImageChops, ImageDraw, ImageStat
        fonts = FontBook(find_cjk_font())
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "001.png"
            im = Image.new("RGB", (400, 300), (255, 255, 255))
            dr = ImageDraw.Draw(im)
            dr.rectangle((0, 0, 399, 299), outline=(0, 0, 0), width=3)
            dr.text((55, 135), "Hello World!", fill=(0, 0, 0), font=fonts.get(34))
            im.save(src)

            zone = (44, 118, 326, 186)   # 只看文字附近，不含画面边框

            def dark(img):
                return img.convert("L").point(lambda v: 255 if v < 96 else 0)

            base = ImageStat.Stat(dark(im).crop(zone)).mean[0] / 255.0

            def left_over(img: "Image.Image") -> float:
                """文字区域里还残留多少「深色笔画」（相对原量）。"""
                now = ImageStat.Stat(dark(img).crop(zone)).mean[0] / 255.0
                return now / base if base > 0 else 1.0

            # A) 单测抹字 —— 不掺入新写的字，纯粹看原文有没有被擦掉
            probe = im.copy()
            hit = _try_erase(probe, (50, 125, 320, 180), RenderOptions(), lambda m: None)
            left = left_over(probe)
            checks.append(("抹字：原文笔画被真正擦除（关键回归项）",
                           bool(hit) and base > 0.01 and left <= 0.05,
                           f"原有笔画占区域 {base * 100:.1f}%，抹后残留 {left * 100:.1f}%"))
            checks.append(("抹字：画面边框与其它区域完好",
                           sum(probe.getpixel((1, 150))) < 260 and probe.size == (400, 300),
                           probe.getpixel((1, 150))))

            # B) 整页渲染 —— 新字要写上、尺寸不变
            out = render_page(
                src, [Block(box=(50, 125, 320, 180), text="Hello World!", zh="你好，世界！")],
                fonts, log=lambda m: None)
            after = Image.open(out).convert("RGB")
            added = ImageStat.Stat(ImageChops.multiply(
                dark(after).crop(zone), ImageChops.invert(dark(im).crop(zone)))).mean[0] / 255.0
            checks.append(("嵌字：产出文件且尺寸不变",
                           out.is_file() and after.size == (400, 300), after.size))
            checks.append(("嵌字：新中文已写上", added > 0.005, f"新增笔画 {added * 100:.2f}%"))
    else:
        checks.append(("嵌字渲染", None, "Pillow 未安装，仅可用 --mode text/json"))

    # 11) 气泡比文字框宽得多时，仍要认出它是气泡，并且**不能把气泡轮廓抹掉**
    #     （真实漫画里气泡常和整页差不多宽；早先按「填充是否碰到裁剪框边缘」判定
    #     边界，会把这种气泡误判成"无边界",进而糊掉整格画面）
    if _have_pillow():
        import tempfile
        from PIL import Image, ImageChops, ImageDraw, ImageStat
        fonts = FontBook(find_cjk_font())
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "003.png"
            im = Image.new("RGB", (700, 620), (250, 250, 248))
            dr = ImageDraw.Draw(im)
            dr.rectangle((4, 4, 695, 615), outline=(15, 15, 15), width=5)   # 面板边框
            dr.ellipse((25, 25, 675, 300), fill=(255, 255, 255), outline=(15, 15, 15), width=3)
            dr.text((150, 140), "I can't believe it!", fill=(20, 20, 20), font=fonts.get(38))
            im.save(src)

            tx0, ty0, tx1, ty1 = 140, 130, 570, 190      # 文字所在的框
            zone = (tx0 - 6, ty0 - 6, tx1 + 6, ty1 + 6)

            def dark(img):
                return img.convert("L").point(lambda v: 255 if v < 96 else 0)

            whole_before = sum(1 for v in dark(im).tobytes() if v)
            zone_before = sum(1 for v in dark(im).crop(zone).tobytes() if v)

            probe = im.copy()
            hit = _try_erase(probe, (tx0, ty0, tx1, ty1), RenderOptions(), lambda m: None)
            zone_after = sum(1 for v in dark(probe).crop(zone).tobytes() if v)
            outside_after = sum(1 for v in dark(probe).tobytes() if v) - zone_after

            checks.append(("宽气泡：原文被擦除",
                           bool(hit) and zone_before > 100 and zone_after <= zone_before * 0.05,
                           f"框内笔画 {zone_before} → {zone_after}"))
            checks.append(("宽气泡：气泡轮廓不被误抹（关键回归项）",
                           outside_after >= whole_before - zone_before - 20,
                           f"框外深色 {whole_before - zone_before} → {outside_after}"))

    # 12) 拟声词直接压在画面背景上（没有气泡）：只抹笔画，画面本身一个像素都不动
    if _have_pillow():
        import tempfile
        from PIL import Image, ImageChops, ImageDraw
        fonts = FontBook(find_cjk_font())
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "004.png"
            im = Image.new("RGB", (600, 480), (247, 245, 240))
            dr = ImageDraw.Draw(im)
            for i in range(0, 600, 7):          # 画面纹理，抹错就会一块块消失
                dr.line((i, 0, i - 200, 480), fill=(226, 222, 214), width=2)
            dr.text((200, 190), "BANG!!", fill=(18, 18, 18), font=fonts.get(62))
            im.save(src)

            # 注意 box 右边界故意**小于**文字实际宽度：模型给的框常常只圈住文字大半，
            # 紧贴框外的那部分（这里就是末尾的 "!!"）必须一并抹掉，否则原文留个尾巴。
            box = (195, 180, 352, 268)
            full_text = (195, 180, 420, 268)        # 文字实际占用的范围
            bx0, by0, bx1, by1 = box
            bw, bh = bx1 - bx0, by1 - by0
            keep_out = (max(0, bx0 - int(bw * 1.2)), max(0, by0 - int(bh * 1.2)),
                        min(600, bx1 + int(bw * 1.2)), min(480, by1 + int(bh * 1.2)))

            def dark(img):
                return img.convert("L").point(lambda v: 255 if v < 96 else 0)

            before_dark = sum(1 for v in dark(im).crop(full_text).tobytes() if v)

            probe = im.copy()
            hit = _try_erase(probe, box, RenderOptions(), lambda m: None)
            after_dark = sum(1 for v in dark(probe).crop(full_text).tobytes() if v)

            # 允许改动之外的地方必须逐字节不变
            mask_keep = Image.new("L", im.size, 255)
            ImageDraw.Draw(mask_keep).rectangle(keep_out, fill=0)
            diff = ImageChops.difference(im, probe)
            changed_outside = sum(1 for v in ImageChops.multiply(
                diff.convert("L"), mask_keep).tobytes() if v)

            checks.append(("画面上拟声词：只抹笔画",
                           bool(hit) and before_dark > 100 and after_dark <= before_dark * 0.1,
                           f"笔画 {before_dark} → {after_dark}"))
            checks.append(("画面上拟声词：框外那一截也抹掉（关键回归项）",
                           after_dark <= before_dark * 0.1,
                           f"含框外全文 {before_dark} → {after_dark}"))
            checks.append(("画面上拟声词：画面纹理不被涂改（关键回归项）",
                           changed_outside == 0,
                           f"文字框外被改动 {changed_outside} 像素"))
    else:
        checks.append(("气泡 / 拟声词回归用例", None, "Pillow 未安装"))

    # 13) 杂色底不硬抹，退回文字框
    if _have_pillow():
        import tempfile
        from PIL import Image
        import random
        fonts = FontBook(find_cjk_font())
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "002.png"
            rnd = random.Random(7)
            im = Image.new("RGB", (300, 200))
            im.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256))
                        for _ in range(300 * 200)])
            im.save(src)
            out = render_page(src, [Block(box=(80, 60, 220, 140), zh="嘈杂底")], fonts,
                              opt=RenderOptions(style="auto"), log=lambda m: None)
            checks.append(("杂色底自动退回文字框（不报错）", out.is_file(), str(out)))

    # 14) 吸收阶段必须真的会生长。
    # 这里专门设一道单元级的门槛，因为吸收曾经**静默地什么都不做**：缓冲区误用了 nb
    # （0 = 未标记），而扫描线填充只认 255 这个「待填」值，一个像素也填不动。
    # 端到端用例（"BANG!!" 那条）当时是靠种子窗口恰好吃住字形才勉强过的，看不出毛病。
    if _have_pillow():
        from PIL import Image, ImageChops, ImageDraw
        w, h = 200, 120
        im = Image.new("RGB", (w, h), (250, 250, 250))
        dr = ImageDraw.Draw(im)
        dr.rectangle((30, 30, 49, 59), fill=(20, 20, 20))     # 种子块
        dr.rectangle((70, 30, 89, 59), fill=(20, 20, 20))     # 隔 21 像素的第二块
        d = ImageChops.difference(im, Image.new("RGB", (w, h), (250, 250, 250)))
        r, g, b = d.split()
        nonbg = ImageChops.lighter(ImageChops.lighter(r, g), b).point(
            lambda v: 255 if v >= 64 else 0)
        nb = _seed_strokes(nonbg, w, h, (28, 28, 51, 61), (0, 0, w, h))
        first = nb.count(128)
        nb = _absorb_strokes(nb, nonbg, w, h, 24, 5000, 100000, rounds=4,
                             win=(0, 0, w, h))
        checks.append(("吸收阶段确实会把框外下一块吸进来（曾在缓冲区语义上静默失效）",
                       first > 100 and nb.count(128) >= first + 300,
                       f"{first} → {nb.count(128)}"))

    # 15) 文字顺着贯穿画面的线条连出去：宁可整块放弃，也不能把那根线抹掉。
    # 第 317 章第 3 页真实出现过：文字的抗锯齿边缘接到面板上的整宽灰底和一根竖线，
    # 种子顺着连通性把 27 万像素一次吞掉，半格画面被涂白。
    if _have_pillow():
        from PIL import Image, ImageChops, ImageDraw
        fonts = FontBook(find_cjk_font())
        w, h = 400, 300
        im = Image.new("RGB", (w, h), (250, 250, 250))
        dr = ImageDraw.Draw(im)
        dr.rectangle((196, 0, 199, h - 1), fill=(30, 30, 30))     # 贯穿整幅画的竖线
        dr.text((120, 130), "BOOM", fill=(30, 30, 30), font=fonts.get(48))
        box = (110, 125, 230, 185)

        probe = im.copy()
        _try_erase(probe, box, RenderOptions(), lambda m: None)
        d = ImageChops.difference(im, probe).convert("L")
        far = max(d.crop((0, 0, w, 70)).tobytes())                # 线条最上面那一段
        changed = sum(1 for v in d.tobytes() if v)
        checks.append(("贯穿画面的线条不被抹掉（关键回归项）",
                       far == 0, f"线条远端最大改动 {far}"))
        checks.append(("连通到画面结构时改动量受控（关键回归项）",
                       changed <= int((box[2] - box[0]) * (box[3] - box[1]) * 2),
                       f"整页改动 {changed} 像素"))

    # 12) 请求体正确性（不联网，只校验拼装）
    cfg = ApiConfig(base="https://example.com/v1", key="sk-x", model="m")
    checks.append(("接口地址拼接", cfg.endpoint == "https://example.com/v1/chat/completions",
                   cfg.endpoint))
    cfg2 = ApiConfig(base="https://example.com/v1/chat/completions")
    checks.append(("已含路径不重复拼", cfg2.endpoint == "https://example.com/v1/chat/completions",
                   cfg2.endpoint))

    # 13) 标准库读图片尺寸 —— 不装 Pillow 时坐标换算全靠它
    import struct as _struct
    import zlib as _zlib

    def _png(w: int, h: int) -> bytes:
        raw = b"".join(b"\x00" + b"\xff\xff\xff" * w for _ in range(h))

        def chunk(tag: bytes, data: bytes) -> bytes:
            return (_struct.pack(">I", len(data)) + tag + data
                    + _struct.pack(">I", _zlib.crc32(tag + data) & 0xFFFFFFFF))
        return (b"\x89PNG\r\n\x1a\n"
                + chunk(b"IHDR", _struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", _zlib.compress(raw))
                + chunk(b"IEND", b""))

    checks.append(("标准库读 PNG 尺寸", image_size_from_bytes(_png(320, 480)) == (320, 480),
                   image_size_from_bytes(_png(320, 480))))
    gif = b"GIF89a" + _struct.pack("<HH", 64, 90) + b"\x00" * 32
    checks.append(("标准库读 GIF 尺寸", image_size_from_bytes(gif) == (64, 90),
                   image_size_from_bytes(gif)))
    bmp = b"BM" + b"\x00" * 16 + _struct.pack("<ii", 128, 256) + b"\x00" * 16
    checks.append(("标准库读 BMP 尺寸", image_size_from_bytes(bmp) == (128, 256),
                   image_size_from_bytes(bmp)))
    checks.append(("乱码不会误判成图片", image_size_from_bytes(b"\x00" * 100) is None,
                   image_size_from_bytes(b"\x00" * 100)))

    # 13) 双引擎：分派、缓存隔离、缺依赖时的报错
    k_vis = TranslateCache.key(b"abc", "m", True)
    k_ocr = TranslateCache.key(b"abc", "m", True, "ocr")
    checks.append(("缓存键：两种引擎不串味（否则换了引擎看不出变化）", k_vis != k_ocr,
                   (k_vis, k_ocr)))
    checks.append(("缓存键：vision 保持老格式，老缓存不失效（省的是真金白银）",
                   k_vis == TranslateCache.key(b"abc", "m", True, "vision"), k_vis))

    checks.append(("引擎开关：默认走视觉", TranslateOptions().engine == "vision"))
    checks.append(("引擎开关：ocr 能识别出来", TranslateOptions(engine="ocr").use_ocr))
    checks.append(("引擎开关：大小写不敏感", TranslateOptions(engine="OCR").use_ocr))
    checks.append(("引擎开关：paddle 能识别出来",
                   TranslateOptions(engine="paddle").use_paddle))
    checks.append(("引擎开关：ppocr 能识别出来",
                   TranslateOptions(engine="ppocr").use_ppocr
                   and TranslateOptions(engine="PPOCR").use_ppocr))
    checks.append(("引擎开关：umi 能识别出来",
                   TranslateOptions(engine="umi").use_umi
                   and TranslateOptions(engine="UMI").use_umi))
    checks.append(("引擎开关：四个识别引擎都走「识别 + 免费翻译」这条下游",
                   TranslateOptions(engine="paddle").recognized_engine
                   and TranslateOptions(engine="ocr").recognized_engine
                   and TranslateOptions(engine="ppocr").recognized_engine
                   and TranslateOptions(engine="umi").recognized_engine
                   and not TranslateOptions(engine="vision").recognized_engine))
    checks.append(("引擎开关：五个引擎互斥（任意一个引擎只能命中一个开关）",
                   sum(bool(TranslateOptions(engine=e).use_paddle)
                       + bool(TranslateOptions(engine=e).use_ocr)
                       + bool(TranslateOptions(engine=e).use_ppocr)
                       + bool(TranslateOptions(engine=e).use_umi)
                       for e in ("vision", "ocr", "paddle", "ppocr", "umi")) == 4))
    # engine_fallback 改过名（原 paddle_fallback）。别名要还能读 —— 老脚本/老配置
    # 里写的是旧名字，读不到会静默按默认值走，那是「改了设置但没生效」的老毛病。
    checks.append(("兜底开关：正式字段是 engine_fallback，旧的 paddle_fallback 仍可读",
                   TranslateOptions(engine="paddle",
                                    engine_fallback=False).paddle_fallback is False
                   and TranslateOptions(engine="paddle").paddle_fallback is True))

    # 缓存键：换引擎必须换键，否则换了引擎却拿到旧结果
    k_pd = TranslateCache.key(b"abc", "m", True, "paddle-PaddleOCR-VL-1.6")
    k_pd2 = TranslateCache.key(b"abc", "m", True, "paddle-别的模型")
    checks.append(("缓存键：paddle 与 ocr/vision 不撞",
                   len({TranslateCache.key(b"abc", "m", True, x)
                        for x in ("vision", "ocr", "paddle-PaddleOCR-VL-1.6")}) == 3,
                   k_pd))
    checks.append(("缓存键：paddle 换模型要换键（否则换模型但输出不变）",
                   k_pd != k_pd2, (k_pd, k_pd2)))
    checks.append(("缓存键：engine_tag 把模型名带进摘要",
                   TranslateOptions(engine="paddle").engine_tag
                   != TranslateOptions(engine="paddle",
                                       paddle_model="别的模型").engine_tag,
                   TranslateOptions(engine="paddle").engine_tag))
    checks.append(("缓存键：engine_tag 认得出是哪个引擎",
                   TranslateOptions(engine="paddle").engine_tag.startswith("paddle-")
                   and TranslateOptions(engine="ocr").engine_tag.startswith("ocr-")
                   and TranslateOptions(engine="ppocr").engine_tag.startswith("ppocr-"),
                   (TranslateOptions(engine="paddle").engine_tag,
                    TranslateOptions(engine="ocr").engine_tag,
                    TranslateOptions(engine="ppocr").engine_tag)))
    # ppocr 与 paddle 用同一个在线服务，但结构/粒度都不同，缓存绝不能互串
    checks.append(("缓存键：ppocr 与 paddle 不撞（同服务但不同任务类型）",
                   len({TranslateCache.key(b"abc", "m", True, x)
                        for x in (TranslateOptions(engine="paddle").engine_tag,
                                  TranslateOptions(engine="ppocr").engine_tag,
                                  TranslateOptions(engine="ocr").engine_tag)}) == 3,
                   (TranslateOptions(engine="paddle").engine_tag,
                    TranslateOptions(engine="ppocr").engine_tag)))
    checks.append(("缓存键：ppocr 换模型要换键",
                   TranslateOptions(engine="ppocr").engine_tag
                   != TranslateOptions(engine="ppocr",
                                       ppocr_model="PP-OCRv5").engine_tag))
    checks.append(("缓存键：ppocr 改置信度下限要换键（聚合/过滤结果会变）",
                   TranslateOptions(engine="ppocr").engine_tag
                   != TranslateOptions(engine="ppocr",
                                       ocr_min_score=0.7).engine_tag))
    checks.append(("缓存键：ppocr 改气泡行距比要换键（成块结果会变）",
                   TranslateOptions(engine="ppocr").engine_tag
                   != TranslateOptions(engine="ppocr",
                                       ocr_gap_ratio=0.5).engine_tag))
    # 改了识别设置却不换缓存 = 「改了设置但输出没变」，日志还看不出来
    checks.append(("缓存键：改识别语种要换键",
                   TranslateOptions(engine="ocr", ocr_lang="auto").engine_tag
                   != TranslateOptions(engine="ocr", ocr_lang="korean").engine_tag))
    checks.append(("缓存键：改水印表要换键",
                   TranslateOptions(engine="ocr").engine_tag
                   != TranslateOptions(engine="ocr",
                                       ocr_extra_watermarks="ACME").engine_tag))
    checks.append(("缓存键：关掉水印过滤要换键",
                   TranslateOptions(engine="ocr").engine_tag
                   != TranslateOptions(engine="ocr",
                                       ocr_drop_watermark=False).engine_tag))
    checks.append(("缓存键：改切片高度要换键",
                   TranslateOptions(engine="ocr", ocr_slice_h=800).engine_tag
                   != TranslateOptions(engine="ocr", ocr_slice_h=1200).engine_tag))
    # umi：换语言 / 换自定义参数 / 换切片高都要换键；但**换地址不该换键**
    checks.append(("缓存键：umi 与其它四个引擎都不撞",
                   len({TranslateCache.key(b"abc", "m", True, x)
                        for x in (TranslateOptions(engine="vision").engine_tag,
                                  TranslateOptions(engine="ocr").engine_tag,
                                  TranslateOptions(engine="paddle").engine_tag,
                                  TranslateOptions(engine="ppocr").engine_tag,
                                  TranslateOptions(engine="umi").engine_tag)}) == 5,
                   TranslateOptions(engine="umi").engine_tag))
    checks.append(("缓存键：umi 换语言要换键（识别结果会变）",
                   TranslateOptions(engine="umi").engine_tag
                   != TranslateOptions(engine="umi",
                                       umi_lang="models/config_korean.txt")
                   .engine_tag))
    checks.append(("缓存键：umi 换自定义参数要换键",
                   TranslateOptions(engine="umi").engine_tag
                   != TranslateOptions(engine="umi",
                                       umi_options='{"ocr.cls": true}')
                   .engine_tag))
    checks.append(("缓存键：umi 改切片高度要换键",
                   TranslateOptions(engine="umi", umi_slice_h=800).engine_tag
                   != TranslateOptions(engine="umi", umi_slice_h=1200).engine_tag))
    checks.append(("缓存键：umi 换地址**不该**换键（换端口不改变识别结果）",
                   TranslateOptions(engine="umi",
                                    umi_url="http://127.0.0.1:1225").engine_tag
                   == TranslateOptions(engine="umi",
                                       umi_url="http://127.0.0.1:1224")
                   .engine_tag))
    checks.append(("缓存键：同样的设置必须给出同样的键（否则缓存永不命中）",
                   TranslateOptions(engine="ocr").engine_tag
                   == TranslateOptions(engine="ocr").engine_tag))
    checks.append(("缓存键：vision 的 tag 不带后缀（老缓存仍然有效）",
                   TranslateOptions(engine="vision").engine_tag == "vision"))

    # 分派：OCR 引擎那条路不该碰视觉客户端（没配 Key 也要能跑）
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "001.png"
        p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 60)
        t = Translator(None, ApiConfig(base="http://x/v1", model="m"), log=lambda m: None)
        called = {}

        def fake_ocr(path, opt):
            called["ocr"] = True
            return "en", [Block(box=(1, 2, 30, 40), text="HI", zh="嗨")], 1

        def fake_paddle(path, opt):
            called["paddle"] = True
            return "en", [Block(box=(1, 2, 30, 40), text="HI", zh="嗨")], 1

        def fake_ppocr(path, opt):
            called["ppocr"] = True
            return "en", [Block(box=(1, 2, 30, 40), text="HI", zh="嗨")], 1

        def fake_umi(path, opt):
            called["umi"] = True
            return "en", [Block(box=(1, 2, 30, 40), text="HI", zh="嗨")], 1

        def fake_vision(path, opt):
            called["vision"] = True
            return "en", [], 1

        def fake_local(path, opt):
            called["local"] = True
            return "en", [Block(box=(1, 2, 30, 40), text="HI", zh="嗨")], 1

        t._ask_page_ocr = fake_ocr        # type: ignore[method-assign]
        t._ask_page_paddle = fake_paddle  # type: ignore[method-assign]
        t._ask_page_ppocr = fake_ppocr    # type: ignore[method-assign]
        t._ask_page_umi = fake_umi        # type: ignore[method-assign]
        t._ask_page_vision = fake_vision  # type: ignore[method-assign]
        t._ask_page_local = fake_local    # type: ignore[method-assign]
        t._ask_page(p, TranslateOptions(engine="ocr"))
        checks.append(("分派：engine=ocr 走本地引擎", called.get("ocr") is True, called))
        t._ask_page(p, TranslateOptions(engine="paddle"))
        checks.append(("分派：engine=paddle 走 PaddleOCR-VL 那条路",
                       called.get("paddle") is True, called))
        t._ask_page(p, TranslateOptions(engine="ppocr"))
        checks.append(("分派：engine=ppocr 走 PP-OCRv6 那条路",
                       called.get("ppocr") is True, called))
        t._ask_page(p, TranslateOptions(engine="umi"))
        checks.append(("分派：engine=umi 走 Umi-OCR 那条路",
                       called.get("umi") is True, called))
        t._ask_page(p, TranslateOptions(engine="local"))
        checks.append(("分派：engine=local 走本地汉化服务那条路",
                       called.get("local") is True, called))
        t._ask_page(p, TranslateOptions(engine="vision"))
        checks.append(("分派：engine=vision 走视觉模型", called.get("vision") is True, called))

        # 混合兜底：PaddleOCR-VL 一个文件没给字时，自动用本地 OCR 补这一页
        t4 = Translator(None, ApiConfig(base="http://x/v1", model="m"), log=lambda m: None)

        class _ZeroPaddle:
            def read_blocks(self, path, keep_sfx=True):
                return "en", [], 1

        class _OcrBack:
            def read_blocks(self, path, keep_sfx=True):
                return "en", [Block(box=(1, 2, 30, 40), text="HELLO", zh="")], 3

        class _FakeMt:
            def translate(self, texts, src):
                return [f"译:{t}" for t in texts]

        t4._paddle_engine = lambda opt: _ZeroPaddle()   # type: ignore[method-assign]
        t4._ocr_engine = lambda opt: _OcrBack()         # type: ignore[method-assign]
        t4._mt_engine = lambda opt: _FakeMt()           # type: ignore[method-assign]
        lang_f, blks_f, ns_f = t4._ask_page_paddle(p, TranslateOptions(engine="paddle"))
        checks.append(("混合兜底：paddle 给 0 块时自动改用 RapidOCR 补这一页",
                       lang_f == "en" and len(blks_f) == 1
                       and blks_f[0].text == "HELLO" and ns_f == 3,
                       (lang_f, [b.text for b in blks_f], ns_f)))

        # 兜底关掉时，paddle 给 0 块就真的留白（不调 ocr）
        t5 = Translator(None, ApiConfig(base="http://x/v1", model="m"), log=lambda m: None)
        t5._paddle_engine = lambda opt: _ZeroPaddle()   # type: ignore[method-assign]
        called_ocr = {}
        class _OcrBack2:
            def read_blocks(self, path, keep_sfx=True):
                called_ocr["x"] = True
                return "en", [Block(box=(1, 2, 30, 40), text="HELLO", zh="")], 3
        t5._ocr_engine = lambda opt: _OcrBack2()         # type: ignore[method-assign]
        lang5, blks5, _ = t5._ask_page_paddle(
            p, TranslateOptions(engine="paddle", engine_fallback=False))
        checks.append(("混合兜底：关掉兜底时 paddle 给 0 块就留白（不调 ocr）",
                       lang5 == "en" and blks5 == [] and not called_ocr,
                       (lang5, [b.text for b in blks5], called_ocr)))

        # PP-OCRv6 走的是同一条公共路径，兜底行为要一致
        t6 = Translator(None, ApiConfig(base="http://x/v1", model="m"), log=lambda m: None)
        t6._ppocr_engine = lambda opt: _ZeroPaddle()    # type: ignore[method-assign]
        t6._ocr_engine = lambda opt: _OcrBack()         # type: ignore[method-assign]
        t6._mt_engine = lambda opt: _FakeMt()           # type: ignore[method-assign]
        lang_p, blks_p, ns_p = t6._ask_page_ppocr(p, TranslateOptions(engine="ppocr"))
        checks.append(("混合兜底：ppocr 给 0 块时也自动改用 RapidOCR 补这一页",
                       lang_p == "en" and len(blks_p) == 1
                       and blks_p[0].text == "HELLO" and ns_p == 3,
                       (lang_p, [b.text for b in blks_p], ns_p)))

        # 「主力引擎这一页只读一次」。在线引擎的 read_blocks 是「提交任务 + 等结果」，
        # 读一次就是一次网络往返。_ask_page_hybrid 必须先读一遍才知道要不要兜底，
        # 若下游再读一遍就等于每页提交两个任务 —— 等待时间翻倍，在计费/限流上也白花。
        # 这条只能靠计数测：功能断言全绿，只有次数会露馅。
        t8 = Translator(None, ApiConfig(base="http://x/v1", model="m"), log=lambda m: None)
        reads = {"n": 0}

        class _Counting:
            def read_blocks(self, path, keep_sfx=True):
                reads["n"] += 1
                return "en", [Block(box=(1, 2, 30, 40), text="HELLO", zh="")], 1

        t8._ppocr_engine = lambda opt: _Counting()      # type: ignore[method-assign]
        t8._mt_engine = lambda opt: _FakeMt()           # type: ignore[method-assign]
        lang_c, blks_c, _ = t8._ask_page_ppocr(p, TranslateOptions(engine="ppocr"))
        checks.append(("在线引擎：一页只读一次（否则每页提交两个任务、等待翻倍）",
                       reads["n"] == 1 and len(blks_c) == 1,
                       (reads, lang_c, [b.text for b in blks_c])))

        # Umi-OCR 走的是同一条公共路径，兜底行为要一致
        t9 = Translator(None, ApiConfig(base="http://x/v1", model="m"), log=lambda m: None)
        t9._umi_engine = lambda opt: _ZeroPaddle()      # type: ignore[method-assign]
        t9._ocr_engine = lambda opt: _OcrBack()         # type: ignore[method-assign]
        t9._mt_engine = lambda opt: _FakeMt()           # type: ignore[method-assign]
        lang_u, blks_u, ns_u = t9._ask_page_umi(p, TranslateOptions(engine="umi"))
        checks.append(("混合兜底：umi 给 0 块时也自动改用 RapidOCR 补这一页",
                       lang_u == "en" and len(blks_u) == 1
                       and blks_u[0].text == "HELLO" and ns_u == 3,
                       (lang_u, [b.text for b in blks_u], ns_u)))

        # Umi-OCR 没启动 → 整章降级到本地 OCR，而不是整个任务失败。
        # 这是 umi 最可能的失败模式（比在线引擎的"网络不通"更常见），所以专门顶一条。
        ta = Translator(None, ApiConfig(base="http://x/v1", model="m"), log=lambda m: None)
        ta._ocr_engine = lambda opt: _OcrBack()         # type: ignore[method-assign]
        ta._mt_engine = lambda opt: _FakeMt()           # type: ignore[method-assign]

        def _no_server(opt):
            raise TranslateError("连不上 Umi-OCR 的本地服务")

        ta._umi_engine = _no_server                       # type: ignore[method-assign]
        lang_x, blks_x, _ = ta._ask_page_umi(p, TranslateOptions(engine="umi"))
        checks.append(("降级：Umi-OCR 没启动时整章改用本地 OCR（不整任务失败）",
                       lang_x == "en" and len(blks_x) == 1
                       and blks_x[0].text == "HELLO",
                       (lang_x, [b.text for b in blks_x])))
        checks.append(("降级：降级只判一次（标志位记住，后续页不再重试 Umi）",
                       ta._umi_disabled is True, ta._umi_disabled))

        # 在线引擎建不起来（缺 token）时整章降级：ppocr 也要走这条路，而不是整任务失败
        t7 = Translator(None, ApiConfig(base="http://x/v1", model="m"), log=lambda m: None)
        t7._ocr_engine = lambda opt: _OcrBack()         # type: ignore[method-assign]
        t7._mt_engine = lambda opt: _FakeMt()           # type: ignore[method-assign]

        def _boom(opt):
            raise TranslateError("没有 token")

        t7._ppocr_engine = _boom                          # type: ignore[method-assign]
        lang_d, blks_d, _ = t7._ask_page_ppocr(p, TranslateOptions(engine="ppocr"))
        checks.append(("降级：ppocr 建不起来时整章改用本地 OCR（不整任务失败）",
                       lang_d == "en" and len(blks_d) == 1 and blks_d[0].text == "HELLO",
                       (lang_d, [b.text for b in blks_d])))
        checks.append(("降级：降级只判一次（标志位记住，后续页不再重试在线引擎）",
                       t7._ppocr_disabled is True, t7._ppocr_disabled))

        # 本地汉化服务（local）：译文由服务端给，必须**不经过**免费翻译链，
        # 且服务没起来时整章降级到本地 OCR —— 和 umi 一样的失败模式。
        t8 = Translator(None, ApiConfig(base="http://x/v1", model="m"), log=lambda m: None)
        t8._ocr_engine = lambda opt: _OcrBack()          # type: ignore[method-assign]
        t8._mt_engine = lambda opt: _FakeMt()            # type: ignore[method-assign]

        class _FakeLocal:
            """冒充 manga_ocr_bridge.LocalEngine，只实现 _ask_page_local 用到的那点。"""

            def read_page_bytes(self, data, name, keep_sfx=True, size=None, want_image=False):
                return "en", [((10, 20, 90, 60), "HELLO", "你好"),
                              ((10, 80, 90, 120), "BYE", "再见")], 1, (b"JPEG" if want_image else None)

        t8._local_engine = lambda opt: _FakeLocal()      # type: ignore[method-assign]
        lang_l, blks_l, _ = t8._ask_page_local(p, TranslateOptions(engine="local"))
        checks.append(("local：一页的译文直接来自服务端（不调免费翻译链）",
                       lang_l == "en" and [b.zh for b in blks_l] == ["你好", "再见"],
                       [b.zh for b in blks_l]))
        checks.append(("local：原文与框一并保留（渲染层要靠它抹字）",
                       blks_l[0].text == "HELLO" and blks_l[0].box == (10, 20, 90, 60),
                       (blks_l[0].text, blks_l[0].box)))

        # 中文页：服务端判出 zh 就不该再嵌一遍
        class _ZhLocal:
            def read_page_bytes(self, data, name, keep_sfx=True, size=None, want_image=False):
                return "zh", [((1, 2, 30, 40), "你好", "你好")], 1, None

        t8._local_engine = lambda opt: _ZhLocal()        # type: ignore[method-assign]
        lang_z, blks_z, _ = t8._ask_page_local(p, TranslateOptions(engine="local"))
        checks.append(("local：本来就是中文的页不重复翻译/嵌字",
                       lang_z == "zh" and blks_z == [], (lang_z, blks_z)))

        # 服务没起来 → 整章降级到本地 OCR，且只判一次
        t9 = Translator(None, ApiConfig(base="http://x/v1", model="m"), log=lambda m: None)
        t9._ocr_engine = lambda opt: _OcrBack()          # type: ignore[method-assign]
        t9._mt_engine = lambda opt: _FakeMt()            # type: ignore[method-assign]

        def _no_svc(opt):
            raise TranslateError("连不上本地汉化服务 http://127.0.0.1:8000")

        t9._local_engine = _no_svc                        # type: ignore[method-assign]
        lang_s, blks_s, _ = t9._ask_page_local(p, TranslateOptions(engine="local"))
        checks.append(("降级：本地汉化服务没起来时整章改用本地 OCR（不整任务失败）",
                       lang_s == "en" and len(blks_s) == 1 and blks_s[0].text == "HELLO",
                       (lang_s, [b.text for b in blks_s])))
        checks.append(("降级：local 的降级标志同样只判一次",
                       t9._local_disabled is True, t9._local_disabled))

        # 关掉兜底时，服务不可用必须原样抛错（别把「没装服务」静默变成「图上一片空白」）
        t10 = Translator(None, ApiConfig(base="http://x/v1", model="m"), log=lambda m: None)
        t10._local_engine = _no_svc                       # type: ignore[method-assign]
        checks.append(("local：关掉兜底时服务不可用要抛错，不静默留白",
                       _raises_msg(lambda: t10._ask_page_local(
                           p, TranslateOptions(engine="local", engine_fallback=False)),
                           "连不上"), None))

        # 视觉引擎但没给客户端 → 要给人话，而不是 AttributeError。
        # 注意用新的实例：上面给 t 打的是实例级补丁，连同路的 _ask_page_vision 都被换掉了。
        t2 = Translator(None, ApiConfig(base="http://x/v1", model="m"), log=lambda m: None)
        checks.append(("视觉引擎缺客户端时给人话错误",
                       _raises_msg(lambda: t2._ask_page(p, TranslateOptions(engine="vision")),
                                   "视觉引擎"),
                       None))

        # PaddleOCR-VL 缺 token → 建引擎时当场报人话，别等第一页跑一半才 401
        t3 = Translator(None, ApiConfig(base="http://x/v1", model="m"), log=lambda m: None)
        saved = os.environ.pop("PADDLEOCR_TOKEN", None)
        try:
            checks.append(("paddle 缺 token 时给人话错误（含怎么配）",
                           _raises_msg(
                               lambda: t3._paddle_engine(TranslateOptions(engine="paddle")),
                               "没有 token"),
                           None))
            # PP-OCRv6 与 paddle 共用 token，缺了也要给人话
            checks.append(("ppocr 缺 token 时给人话错误（含怎么配）",
                           _raises_msg(
                               lambda: t3._ppocr_engine(TranslateOptions(engine="ppocr")),
                               "没有 token"),
                           None))
        finally:
            if saved is not None:
                os.environ["PADDLEOCR_TOKEN"] = saved

    if _have_pillow():
        import io as _io
        from PIL import Image
        for fmt, want in (("JPEG", (200, 150)), ("WEBP", (200, 150))):
            buf = _io.BytesIO()
            Image.new("RGB", want, (255, 255, 255)).save(buf, format=fmt)
            got = image_size_from_bytes(buf.getvalue())
            checks.append((f"标准库读 {fmt} 尺寸", got == want, got))

    print("翻译模块离线自检\n" + "=" * 56)
    bad = 0
    skipped = 0
    # info 是可选的第 3 项（*rest），省得每条断言都写个 None
    for name, ok, *rest in checks:
        info = rest[0] if rest else None
        if ok is None:                       # None = 环境不具备，跳过（不算失败）
            skipped += 1
            print("  - " + name + f"（跳过：{info}）")
            continue
        print(("  √ " if ok else "  × ") + name)
        if not ok:
            bad += 1
            print(f"      实际：{info}")
    print("=" * 56)
    total = len(checks) - skipped
    print(f"{total - bad}/{total} 项通过"
          + (f"，{bad} 项失败" if bad else "")
          + (f"，{skipped} 项跳过" if skipped else ""))
    if skipped:
        print("（跳过项都是嵌字相关，装 Pillow 后即可覆盖：pip install pillow）")
    return 0 if not bad else 1


def have_pillow() -> bool:
    """嵌字回图依赖 Pillow；纯文本/JSON 模式则不需要。"""
    try:
        import PIL  # noqa: F401
        return True
    except ImportError:
        return False


_have_pillow = have_pillow          # 内部旧名，保留兼容


if __name__ == "__main__":
    sys.exit(_selftest())
