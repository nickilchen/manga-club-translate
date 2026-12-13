#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地 OCR 引擎：把漫画页读成「文字块」，识别在本地做、不联网、不花 API 钱。

职责边界（很重要，别把这层写胖）：
    本模块只负责「图 → 块（原文）」这一件事。
    翻译交给 manga18_freetrans，抹字嵌字复用 manga18_translate 的渲染层。
    两边都只认一个结构：box / text / zh / kind —— 所以换引擎不动下游。

为什么值得做这个引擎：视觉模型按图计费，一章几十页下来是几毛到几块；
本体力全在 CPU 上，除了电费零成本。代价是失去上下文（免费翻译接口看到的是
孤立句子）和拟声词（手绘艺术字识别不出来）。

依赖（只有走 OCR 引擎时才需要，主程序的下载部分仍是纯标准库）：
    pip install rapidocr-onnxruntime pillow
    韩文还要一次性下个识别模型：见 ensure_rec_model()

实测数据（第 317 章 27 页，Secret Class，英文）：
    70s / 27 页，每页 2.6s；置信度中位 0.83、四分位 0.79–0.87（又高又窄＝认得准）。
"""

from __future__ import annotations

import hashlib
import os
import re
import sys
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent


def _resolve_model_dir() -> Path:
    """模型目录：源码运行时放项目里，打包后放 exe 同目录。

    打包后 __file__ 指向临时解包目录，重启就没了，模型必须落在 exe 旁边
    才能持久化（跨版本升级、重复下载都免疫）。可用 MANGA_OCR_MODELS 覆盖。
    """
    env = os.environ.get("MANGA_OCR_MODELS", "").strip()
    if env:
        return Path(env).expanduser()
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "models"
    return PROJECT_ROOT / "models"


# 识别模型放这里，跨版本升级 pip 包也不会丢
MODEL_DIR = _resolve_model_dir()

# 可下载的识别模型（多语言）。URL 与 sha256 摘自 RapidOCR 官方 default_models.yaml，
# 下载后校验，免得网络中间件塞个半截文件进来还以为装好了。
REC_MODELS: Dict[str, Tuple[str, str]] = {
    "korean": ("https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.7.0"
               "/onnx/PP-OCRv4/rec/korean_PP-OCRv4_rec_infer.onnx",
               "ab151ba9065eccd98f884cf4d927db091be86137276392072edd4f9d43ad7426"),
    "latin": ("https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.7.0"
              "/onnx/PP-OCRv4/rec/latin_PP-OCRv3_rec_infer.onnx",
              "e9d7a33667e8aaa702862975186adf2012e3f390cc0f9422865957125f8071cf"),
    "japan": ("https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.7.0"
              "/onnx/PP-OCRv4/rec/japan_PP-OCRv4_rec_infer.onnx",
              "e1075a67dba758ecfc7ebc78a10ae61c95ac8fb66a9c86fab5541e33f085cb7a"),
}


class OcrError(RuntimeError):
    """OCR 链路的可预期错误（引擎没装、模型缺失等），消息直接给用户看。"""


# --------------------------------------------------------------------------
# 字符 / 语种
# --------------------------------------------------------------------------

def _is_hangul(c: str) -> bool:
    return "\uac00" <= c <= "\ud7a3" or "\u1100" <= c <= "\u11ff" or "\u3130" <= c <= "\u318f"


def _is_kana(c: str) -> bool:
    return "\u3040" <= c <= "\u309f" or "\u30a0" <= c <= "\u30ff"


def _is_cjk(c: str) -> bool:
    return "\u4e00" <= c <= "\u9fff"


def char_stats(text: str) -> Dict[str, int]:
    """统计各类字符数量。语种判定和「这页要不要翻」都靠它。"""
    c = {"hangul": 0, "kana": 0, "cjk": 0, "latin": 0, "digit": 0, "punct": 0}
    for ch in text or "":
        if _is_hangul(ch):
            c["hangul"] += 1
        elif _is_kana(ch):
            c["kana"] += 1
        elif _is_cjk(ch):
            c["cjk"] += 1
        elif ch.isascii() and ch.isalpha():
            c["latin"] += 1
        elif ch.isdigit():
            c["digit"] += 1
        elif not ch.isspace():
            c["punct"] += 1
    return c


def detect_lang(text: str) -> str:
    """判主要语种，返回 zh / ko / ja / en / ""（判不出）。

    为什么按字符比例而不是逐字判：整页拼一起判一次就够，而且短文本（"AH!"）
    逐字判会乱跳。阈值都取「足够多才算数」，判不出就返回空串让调用方兜底。
    """
    c = char_stats(text)
    hangul, kana, cjk, latin = c["hangul"], c["kana"], c["cjk"], c["latin"]
    if hangul >= 4 and hangul >= latin * 0.25:
        return "ko"
    if kana >= 4:
        return "ja"
    if cjk >= 4 and cjk > latin:
        return "zh"
    if latin >= 4:
        return "en"
    return ""


def suspect_cjk_misread(text: str, stats: dict) -> bool:
    """判断一段 OCR 文字是否像「东亚文字被中英模型认坏」。

    auto 模式死锁的辅助判据之一。中英模型认韩/日文时会吐出拉丁碎片
    （`BY Y Io뭐o 로`、`7 彡 丿 ヲ`），detect_lang 因拉丁偏多判成 en，
    于是不换专用模型 —— 整页用错模型，识别乱码、翻译层再按英文编码，全崩。

    但纯文字特征并不可靠（乱码形态千变万化，如 `kIY IooH` 就是一个短词、
    无残留谚文），所以本函数只作为交叉验证的**辅助触发信号**，主判据是
    OCR 置信度（见 read_lines）。信号（满足任一即怀疑）：
      * 残留谚文 / 假名 / 汉字：真英文页几乎不会出现这些字符，出现就是可疑。
      * 大量短拉丁碎片（平均词长 < 2.5 且至少 3 个词）：像被切碎的认错结果，
        而不是正常英文单词（CHANGE/THE/WORLD 平均词长远大于此）。

    配合置信度门控，正常英文页不会命中，不会无谓拖慢英文漫画。
    """
    if not text or not text.strip():
        return False
    # 残留东亚字符 —— 最强的信号
    if stats.get("hangul", 0) or stats.get("kana", 0) or stats.get("cjk", 0):
        return True
    # 大量短拉丁碎片
    import re as _re
    tokens = [t for t in _re.split(r"\W+", text) if t]
    if len(tokens) >= 3:
        avg_len = sum(len(t) for t in tokens) / len(tokens)
        if avg_len < 2.5:
            return True
    return False


def pick_better_lines(lang: str, first: List["LineBox"], second: List[LineBox]):
    """从「中英模型第一遍」和「专用模型重扫」里择优，返回 (语种, 结果)。

    指标优先级：东亚字符数（谚文+假名+汉字）多者胜 → 平均置信度高者胜。
    这样自动模式下：真英文页第一遍就认对、重扫不会更多东亚字符，保留第一遍；
    韩/日文页重扫认出大量谚文/假名，采纳重扫结果并锁定正确语种。
    """
    def density(lines):
        joined = " ".join(l.text for l in lines)
        st = char_stats(joined)
        east = st["hangul"] + st["kana"] + st["cjk"]
        conf = (sum(l.score for l in lines) / len(lines)) if lines else 0.0
        return east, conf

    e1, c1 = density(first)
    e2, c2 = density(second)
    if (e2, c2) > (e1, c1):
        return lang, second
    return detect_lang(" ".join(l.text for l in first)) or lang, first


# 站点水印。这类文字占了检出的 7% 左右，必须挡住 —— 它们既不该翻，
# 翻了还会在图上多糊一块字。
_WM_TOKENS = (
    # 注意写**完整**的水印串，别只写半截。早先写 "READMANGA"，结果台词
    # "I READ MANGA"（我读漫画）被当成水印删掉 —— 漏判只是多糊一块字，
    # 误判是把真台词弄丢，两者代价完全不对等。
    "MANGA18", "READMANGAONLINE", "READCOMIC", "18+ONLINE", "MANGA18CLUB",
    "TOONILY", "MANHWA18", "READMANHWAONLINE",
    "HTTP",        # 网址被切片/遮挡后剩下的 "https:"、"http" 之类碎片
    # 整句话的水印："Thank you for visiting and reading Manga - Manhua - Manhwa AT ..."。
    # 它不含上面任何一个域名词，之前一直漏过去被当成台词翻成了中文糊在图上。
    # 只加整串，不加单独的 "MANGA" / "MANHWA" —— 那样有可能误伤真台词。
    "MANGA-MANHUA-MANHWA", "MANGA-MANHUA", "VISITINGANDREADING",
)

# detect_lang 的返回值 → 要用的识别模型。映射错会拿中英模型去认韩文，
# 输出一串乱码而且不报错，所以这张表必须跟 detect_lang 的返回值一一对上。
BUILTIN_LANGS = frozenset({"", "auto", "ch", "zh", "en", "default"})
LANG_TO_MODEL = {"ko": "korean", "kr": "korean", "ja": "japan", "jp": "japan"}

# 裸域名 / 网址：xxx.com、www.xxx.club/path 之类
_DOMAIN_RE = re.compile(r"^(?:WWW\.)?[A-Z0-9][A-Z0-9\-]{0,62}(?:\.[A-Z]{2,8}){1,3}(?:/\S*)?$")


def is_watermark(text: str, extra: str = "") -> bool:
    """判断是不是站点水印。宁可漏判也别误判 —— 误判会把真台词删掉。"""
    t = re.sub(r"\s+", "", text or "").upper()
    if not t:
        return True
    if any(k in t for k in _WM_TOKENS):
        return True
    if extra:
        for k in extra.split(","):
            k = re.sub(r"\s+", "", k).upper()
            if k and k in t:
                return True
    # 全是符号或数字，没有字母 —— 大概率是装饰/噪点，不是台词
    if not any(ch.isalpha() for ch in t):
        return True
    return bool(_DOMAIN_RE.match(t))


# --------------------------------------------------------------------------
# 行级框
# --------------------------------------------------------------------------

@dataclass
class LineBox:
    """OCR 检出的一行字。box 是整页绝对像素坐标 (x0, y0, x1, y1)。"""
    box: Tuple[int, int, int, int]
    text: str
    score: float = 1.0


@dataclass
class OcrBlock:
    """聚合后的一个文字块，字段与 manga18_translate.Block 一一对应。

    故意不 import 那边的 Block：OCR 层是底层，翻译层是上层，
    底层反过来依赖上层会形成环。这里自带一份，由上层做一次转换。
    """
    box: Tuple[int, int, int, int]
    text: str = ""
    zh: str = ""
    kind: str = "bubble"
    score: float = 1.0
    lines: int = 1

    def as_dict(self, w: int, h: int) -> dict:
        x0, y0, x1, y1 = self.box
        return {
            "box": [round(x0 / w * 1000), round(y0 / h * 1000),
                    round(x1 / w * 1000), round(y1 / h * 1000)],
            "text": self.text, "zh": self.zh, "kind": self.kind,
        }


@dataclass
class OcrOptions:
    """OCR 引擎的全部可调参数。默认值都是拿真图跑出来的，别随手改。"""
    lang: str = "auto"           # auto | ch | korean | en | latin | japan
    rec_model: str = ""          # 直接指定识别模型文件（覆盖 lang 推断）
    det_limit: int = 1600        # 检测模型长边上限
    slice_h: int = 1200          # 切片高度：长条漫必须切，否则文字被缩没
    slice_overlap: int = 150     # 切片重叠
    min_height: int = 30         # 丢弃矮于此的框（RapidOCR 默认值，实测不放宽更好）
    wh_ratio: float = 8.0        # 丢弃宽高比大于此值的框
    text_score: float = 0.5      # 识别置信度下限
    min_chars: int = 2           # 少于此字符数的检出直接丢（噪声）
    gap_ratio: float = 0.85      # 同气泡内行距上限 = 行高 × 该值
    x_overlap: float = 0.35      # 同气泡内两行的水平交叠下限（相对较窄者）
    drop_watermark: bool = True
    extra_watermarks: str = ""   # 逗号分隔的自定义水印词
    seam_tol: int = 3            # 切片接缝容差：贴边的框视为被切断

    def model_key(self, lang: str) -> str:
        """用哪个识别模型：空串 = 包里自带的中英模型。

        单独抽出来是为了让「选模型」这件事能在离线自检里被测到 ——
        它一旦算错就会拿中英模型去认韩文，输出一堆乱码，而且不报错。
        注意 detect_lang 会返回 "zh"/"en"/"ko"/"ja" 这些短码，别直接当模型名用。
        """
        if self.rec_model:
            return self.rec_model
        l = (self.lang if self.lang != "auto" else (lang or "ch")).strip().lower()
        if l in BUILTIN_LANGS:
            return ""
        return LANG_TO_MODEL.get(l, l)

    def model_path(self, lang: str, download: bool = False) -> str:
        """模型文件路径。download=False 时只推算路径，绝不联网。"""
        key = self.model_key(lang)
        if not key:
            return ""
        if key in REC_MODELS:
            if download:
                return str(ensure_rec_model(key))
            return str(MODEL_DIR / Path(REC_MODELS[key][0]).name)
        return key                     # 调用方直接给了文件路径


def _model_url_candidates(url: str) -> List[str]:
    """把主链接换成多源候选，全部是国内可直连的镜像。

    主源 www.modelscope.cn（国内最快最稳），备源裸域名 modelscope.cn，
    再叠加可选的 MANGA_OCR_MIRROR（用户自定义镜像前缀）。各源字节一致、sha256
    相同，哪个通用哪个；下坏的会被校验挡掉并自动换下一个源。
    """
    candidates = [url]
    # www.modelscope.cn -> modelscope.cn（同一服务的两个域名，互为备份）
    if "://www.modelscope.cn/" in url:
        candidates.append(url.replace("://www.modelscope.cn/", "://modelscope.cn/", 1))
    # 用户自定义镜像：MANGA_OCR_MIRROR 可指向任意可直连的 HuggingFace 镜像，
    # 形如 https://hf-mirror.com/RapidAI/RapidOCR/resolve/<rev>/<path>
    custom = os.environ.get("MANGA_OCR_MIRROR", "").strip().rstrip("/")
    m = re.match(r"https?://[^/]+/models/(.+?)/resolve/(.+)$", url)
    if custom and m:
        candidates.append("%s/%s/resolve/%s" % (custom, m.group(1), m.group(2)))
    # 去重保序
    seen: set = set()
    out: List[str] = []
    for u in candidates:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def ensure_rec_model(lang: str, on_bytes=None) -> Path:
    """拿到多语言识别模型，没有就下（多源回退 + sha256 校验，下坏了重下）。

    on_bytes(done, total)：字节级进度回调，total 为 0 表示服务端没给总长。
    """
    info = REC_MODELS.get(lang)
    if not info:
        raise OcrError(f"不认识的语言模型：{lang}（可选：{'、'.join(REC_MODELS)}）")
    url, sha = info
    dst = MODEL_DIR / Path(url).name

    if dst.is_file() and hashlib.sha256(dst.read_bytes()).hexdigest() == sha:
        if on_bytes:
            n = dst.stat().st_size
            on_bytes(n, n)
        return dst

    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + ".part")
    errors: List[str] = []
    urls = _model_url_candidates(url)
    for source_url in urls:
        for attempt in range(1, 3):  # 每个源最多 2 次
            # HTTP Range 断点续传：从 .part 已下载字节继续，断网不重头
            done = tmp.stat().st_size if tmp.is_file() else 0
            mode = "ab" if done > 0 else "wb"
            headers = {"User-Agent": "manga18/1.0"}
            if done > 0:
                headers["Range"] = f"bytes={done}-"
            try:
                req = urllib.request.Request(source_url, headers=headers)
                with urllib.request.urlopen(req, timeout=120) as resp, open(tmp, mode) as fh:
                    code = getattr(resp, "status", 200)
                    if code == 200 and done > 0:  # 服务端不支持 Range，从 0 重发
                        fh.seek(0)
                        fh.truncate()
                        done = 0
                    total = 0
                    crange = resp.headers.get("Content-Range") or ""
                    if "/" in crange:
                        try:
                            total = int(crange.rsplit("/", 1)[1])
                        except ValueError:
                            total = 0
                    if not total:
                        try:
                            total = done + int(resp.headers.get("Content-Length") or 0)
                        except ValueError:
                            total = 0
                    if on_bytes:
                        on_bytes(done, total)
                    while True:
                        chunk = resp.read(1 << 16)
                        if not chunk:
                            break
                        fh.write(chunk)
                        done += len(chunk)
                        if on_bytes:
                            on_bytes(done, total)
                got = hashlib.sha256(tmp.read_bytes()).hexdigest()
                if got != sha:
                    errors.append(f"{source_url.split('/')[2]} 第 {attempt} 次：校验不符（拿到 {got[:12]}…）")
                    # 校验不符：字节可能来自不同版本，删掉 .part 从头下
                    tmp.unlink(missing_ok=True)
                    continue
                tmp.replace(dst)
                return dst
            except (urllib.error.URLError, OSError, TimeoutError) as e:  # noqa: PERF203
                # 网络中断：.part 保留，下次从这里续
                errors.append(f"{source_url.split('/')[2]} 第 {attempt} 次：{type(e).__name__}: {e}")
    # 保留 .part 供下次续传（校验不符的分支已自行删除）
    raise OcrError(
        f"下载 {lang} 识别模型失败（已依次尝试国内镜像，进度保留在 .part，下次续传）：\n  "
        + "\n  ".join(errors) +
        f"\n可以手动下载后放到 {MODEL_DIR}：\n  {url}")


# --------------------------------------------------------------------------
# 去重与聚合（纯逻辑，离线可测）
# --------------------------------------------------------------------------

def overlap_ratio(a: Tuple[int, int, int, int], b: Tuple[int, int, int, int]) -> float:
    """交叠面积 / 较小框面积。

    这里**故意不用 IoU**：同一处被检出两次时两个框常常一大一小地嵌套，
    IoU 会被小框拉低到看不出重复（小框占大框 25% 时 IoU 只有 0.2）。
    实测第 316 章：用 IoU 残留 3 组重复，用这个降到 0 组，平均置信度还升了。
    """
    ix0, iy0 = max(a[0], b[0]), max(a[1], b[1])
    ix1, iy1 = min(a[2], b[2]), min(a[3], b[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter = float((ix1 - ix0) * (iy1 - iy0))
    sa = float((a[2] - a[0]) * (a[3] - a[1]))
    sb = float((b[2] - b[0]) * (b[3] - b[1]))
    small = min(sa, sb)
    return inter / small if small > 0 else 0.0


def _x_overlap(a: Tuple[int, int, int, int], b: Tuple[int, int, int, int]) -> int:
    return max(0, min(a[2], b[2]) - max(a[0], b[0]))


def dedup_lines(lines: Sequence[LineBox], thresh: float = 0.60) -> List[LineBox]:
    """去掉同一处被重复检出的行。

    检测器会让同一块文字出两个框，而且**两次的文字往往不一样**
    （实测 0.57 'AOUMMA' vs 0.70 'AJUMMA'），所以只按文本去重会漏。
    做法：按置信度从高到低扫，与已保留的框交叠过多就丢弃 —— 留认得更好的那个。
    """
    kept: List[LineBox] = []
    for ln in sorted(lines, key=lambda x: -x.score):
        if any(overlap_ratio(ln.box, k.box) > thresh for k in kept):
            continue
        kept.append(ln)
    kept.sort(key=lambda x: (x.box[1], x.box[0]))
    return kept


def _norm_wm(text: str) -> str:
    """水印比对用的归一化：去空白 + 转大写。"""
    return re.sub(r"\s+", "", text or "").upper()


def _wm_hits(joined: str, extra: str = "") -> List[str]:
    """拼起来的一串里命中了哪些水印词。没命中返回空表。

    只认**词表命中**，不认 `is_watermark` 的另外两条（全是数字、裸域名）——
    碎片判定要的是「这几段拼起来正好是一条真水印」，而 "18" 这种碎片用
    「没有字母」就能单独成立，拿它当判据等于没判。
    """
    s = _norm_wm(joined)
    if not s:
        return []
    hits = [k for k in _WM_TOKENS if k in s]
    for k in (extra or "").split(","):
        k = _norm_wm(k)
        if k and k in s:
            hits.append(k)
    return hits


def _same_band(a: LineBox, b: LineBox) -> bool:
    """两行是不是大致同一条横带（水印常被拆成横排的几段）。"""
    h = min(a.box[3] - a.box[1], b.box[3] - b.box[1])
    if h <= 0:
        return False
    ca = (a.box[1] + a.box[3]) / 2.0
    cb = (b.box[1] + b.box[3]) / 2.0
    return abs(ca - cb) <= 0.5 * h


def drop_watermark_fragments(lines: Sequence[LineBox],
                             opt: Optional[OcrOptions] = None) -> List[LineBox]:
    """把「被检测器拆成几段的水印」整组丢掉。

    为什么需要这个：站点水印 `MANGA18FX.COM` 在 Umi-OCR 眼里是**三个横排的行框**
    （`MANGA` / `18` / `FX.COM`，实测第 317 章第 008 页，三段 x 区间还互相重叠）。
    单看每一段都不含完整水印串 —— `FX.COM` 靠裸域名规则丢掉、`18` 靠「没有字母」
    丢掉，只有 `MANGA` 一路通关，被译成「漫画」正好糊在水印的 `MANGA` 上
    （`debug/_umi_vis_008_水印.png`：擦了一半再贴中文，比不擦还难看）。

    **不能**简单把 "MANGA" 追加进 `_WM_TOKENS` —— 那是子串匹配，"I READ MANGA"
    这类真台词会一起被删（`_WM_TOKENS` 的注释里记过这个教训）。所以这里改用
    几何 + 拼接：同一横带、水平首尾相接的连续几行，按 x 顺序拼起来若命中完整
    水印词，则**只丢那些「本身就是命中词的一个片段」的行**。

    最后那半句是关键保险：拼出来的组里若混进一行真台词（比如 `AH!` 恰好紧挨着
    水印），它不会是 `MANGA18` 的子串，所以留着。误删真台词比漏删水印糟得多。
    """
    opt = opt or OcrOptions()
    items = list(lines)
    if len(items) < 2:
        return items

    # 按 y 中心贪心切横带（行高差异大，用 0.5×较小行高 做容差）
    yc = [(b.box[1] + b.box[3]) / 2.0 for b in items]
    order = sorted(range(len(items)), key=lambda i: (yc[i], items[i].box[0]))
    bands: List[List[int]] = []
    for idx in order:
        for band in bands:
            if _same_band(items[band[0]], items[idx]):
                band.append(idx)
                break
        else:
            bands.append([idx])

    drop: set = set()
    for band in bands:
        band.sort(key=lambda i: items[i].box[0])
        # 带内再按「水平相接」切连续段：水印各段的间距是负数（边框互相重叠），
        # 而分处两个气泡的真台词中间一定隔着画面，所以这条判据很宽也不会串。
        runs: List[List[int]] = [[band[0]]]
        for a, b in zip(band, band[1:]):
            h = min(items[a].box[3] - items[a].box[1], items[b].box[3] - items[b].box[1])
            if items[b].box[0] - items[a].box[2] <= 0.6 * max(h, 1):
                runs[-1].append(b)
            else:
                runs.append([b])
        for run in runs:
            if len(run) < 2:
                continue
            # 只在「连续子段」上找命中，允许比整段短 —— 水印可能只是这段里的一节
            for i in range(len(run)):
                for j in range(i + 2, len(run) + 1):
                    seg = run[i:j]
                    hits = _wm_hits("".join(items[k].text for k in seg),
                                    opt.extra_watermarks)
                    if not hits:
                        continue
                    for k in seg:
                        t = _norm_wm(items[k].text)
                        if len(t) >= 2 and any(t in h for h in hits):
                            drop.add(k)
    return [b for i, b in enumerate(items) if i not in drop]


def clean_lines(lines: Iterable[LineBox], opt: Optional[OcrOptions] = None) -> List[LineBox]:
    """去重 → 去水印 → 去过短噪声 → 排阅读顺序。

    顺序不能换：先去掉重复框，水印判定才不会因为「重复框里那个认错的版本
    恰好没命中水印词」而漏网。碎片拼接判定排在逐行水印判定**之前** ——
    逐行判定会把 `FX.COM` 当裸域名先删掉，剩下 `MANGA` 就没有邻居可拼了。
    """
    opt = opt or OcrOptions()
    kept = dedup_lines(list(lines))
    if opt.drop_watermark:
        kept = drop_watermark_fragments(kept, opt)
    out: List[LineBox] = []
    for ln in kept:
        text = (ln.text or "").strip()
        if len(text) < opt.min_chars:
            continue
        if opt.drop_watermark and is_watermark(text, opt.extra_watermarks):
            continue
        if not any(ch.isalnum() for ch in text):
            continue
        out.append(LineBox(box=ln.box, text=text, score=ln.score))
    return out


def _gap_limit(a_h: int, b_h: int, opt: OcrOptions) -> float:
    """允许的最大行距。

    用较小行高做基准，免得一行的字号特别大就把远处的行一起吞进来。
    """
    return max(opt.gap_ratio * min(a_h, b_h), 12.0)


def _join_lines(parts: Sequence[str]) -> str:
    """把同一个气泡里的多行拼成一句。

    两个细节：
    · 行尾连字符 + 下一行小写字母 = 英文断词，要去掉连字符直接接上；
    · 其余情况补空格 —— OCR 给的是行级文本，行与行之间本来就有空格。
    """
    out = ""
    for raw in parts:
        s = raw.strip()
        if not s:
            continue
        if not out:
            out = s
            continue
        if out.endswith("-") and s[:1].islower():
            out = out[:-1] + s
        else:
            out = out + " " + s
    return out


_SENT_END = (".", "!", "?", "…", "。", "！", "？", "」", "』", "”", '"')

# 韩文拟声词/感叹词：短、常带叠字，没有句子词尾。
# 这些压在画面上，翻出来嵌字很突兀，仍应归为 sfx。
_KO_SFX = frozenset({
    "와우", "우와", "와아", "아", "아아", "어", "어어", "응", "음",
    "으음", "하아", "하암", "헉", "허억", "억", "응?", "ㅋㅋ", "ㅋㅋㅋ",
    "ㅎㅎ", "ㅎㅎㅎ", "흐응", "으악", "아악", "으으", "휴", "후우",
    "퍽", "탁", "쿵", "짝", "착", "앗", "어머", "세상에",
})

def _is_korean_text(core: str) -> bool:
    """谚文是否占主体（用于给韩文走专用判据）。"""
    st = char_stats(core)
    return st["hangul"] >= 2 and st["hangul"] >= max(st["latin"], st["cjk"])


def guess_kind(text: str, n_lines: int = 1) -> str:
    """猜这块是气泡台词，还是压在画面上的拟声词／画中字。

    OCR 只给文字、不给画面，所以只能靠**文本形状**判断：短、词少、没有句读
    的多半是拟声词或画家随手写的字。实测一章里这类噪声不少（"Smack"、"AHL"、
    "haa"、"…WH-"），它们被翻出来嵌到画面上会很突兀。

    猜错的代价很小 —— 默认 --no-sfx 不开时照样翻、照样嵌，kind 只影响
    「要不要翻拟声词」这一个开关。所以宁可宽松一点，把噪声挑出来。

    【韩文特判】韩文 OCR 会丢词间空格，一整句台词变成「一个 8 字的长词」，
    套用拉丁文的「词数≤2 且≤12 字符 => sfx」会把大量台词误判成拟声词丢掉。
    韩文是黏着语，台词长短不能按词数判。这里改为宽松保留：
      · 命中拟声词表 / 极短（≤3 谚文字）/ 纯叠字 => sfx
      · 其余一律 bubble —— 多翻一个拟声词的代价远小于丢一句台词
    """
    t = (text or "").strip()
    if n_lines >= 2:
        return "bubble"                      # 多行排版基本只有台词会这样
    core = t.strip(".-_~*·•=,，、;；:： 　")
    if not core:
        return "sfx"

    # ---- 韩文专用判据 ----
    if _is_korean_text(core):
        bare = core.strip("?!.,~… ")
        han = sum(1 for c in bare if _is_hangul(c))
        # 只有「明确是拟声词」或「极短」才判 sfx；其余一律当台词保留。
        # 理由：韩文 OCR 丢空格后，正常台词也是一整串无空格长词，若按拉丁文的
        # 词数/长度猜 sfx，会误杀大量台词（实测 6 句丢了 3 句）。韩文里多翻一个
        # 拟声词的代价远小于丢一句台词，所以这里刻意宽松。
        if bare in _KO_SFX or han <= 3:
            return "sfx"
        if han <= 6 and len(set(bare)) <= 2:   # ㅋㅋ / 하하 / 어어 之类叠字
            return "sfx"
        return "bubble"

    # ---- 拉丁文 / 其它 ----
    words = [w for w in re.split(r"\s+", core) if w]
    if len(core) <= 4 or (len(words) <= 2 and len(core) <= 12):
        if not any(t.endswith(c) for c in _SENT_END):
            return "sfx"
    return "bubble"


def group_lines(lines: Sequence[LineBox], opt: Optional[OcrOptions] = None) -> List[OcrBlock]:
    """把行级框聚成气泡。**这一步不做，结果就不能用。**

    OCR 给的是行框：一个气泡里 6 行字就是 6 个框。而渲染层是「一个框抹一次、
    嵌一次」，直接喂进去会变成一个气泡里 6 块碎片译文互相打架。

    实测几何（第 317 章）：
        同气泡内行间距   −3 ~ +6px
        不同气泡之间     253 ~ 783px
    差了 25 倍以上，所以「行距 ≤ 行高 × 0.85」这条判据阈值随便取都不会串。
    再叠一条「水平区间要交叠」挡住左右并排的两个气泡（它们行距可能是 0）。
    """
    opt = opt or OcrOptions()
    items = clean_lines(lines, opt)
    n = len(items)
    if n == 0:
        return []
    if n == 1:
        b = items[0]
        return [OcrBlock(box=b.box, text=b.text, kind=guess_kind(b.text, 1),
                         score=b.score, lines=1)]

    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    for i in range(n):
        ai = items[i].box
        hi = ai[3] - ai[1]
        wi = ai[2] - ai[0]
        for j in range(i + 1, n):
            aj = items[j].box
            hj = aj[3] - aj[1]
            # items 已按 y0 排序，aj[1] 随 j 单调不减 ⇒ gap 单调不减，可以提前收工
            gap = aj[1] - ai[3]
            if gap > _gap_limit(hi, hj, opt):
                break
            if gap < -0.6 * min(hi, hj):
                continue        # 纵向严重重叠 —— 去重阶段该处理的，不合并
            if _x_overlap(ai, aj) < opt.x_overlap * min(wi, aj[2] - aj[0]):
                continue
            union(i, j)

    buckets: Dict[int, List[LineBox]] = {}
    for i, ln in enumerate(items):
        buckets.setdefault(find(i), []).append(ln)

    out: List[OcrBlock] = []
    for members in buckets.values():
        members.sort(key=lambda l: (l.box[1], l.box[0]))
        text = _join_lines([l.text for l in members])
        out.append(OcrBlock(
            box=(min(l.box[0] for l in members), min(l.box[1] for l in members),
                 max(l.box[2] for l in members), max(l.box[3] for l in members)),
            text=text,
            kind=guess_kind(text, len(members)),
            score=min(l.score for l in members),
            lines=len(members),
        ))
    out.sort(key=lambda b: (b.box[1], b.box[0]))
    return out


# --------------------------------------------------------------------------
# 切片
# --------------------------------------------------------------------------

def plan_slices(h: int, slice_h: int, overlap: int) -> List[Tuple[int, int]]:
    """把高 h 的长条切成 [(y0, y1), ...]。末段太窄就并进前一段。"""
    slice_h = max(64, int(slice_h))
    if h <= slice_h:
        return [(0, max(0, h))]
    step = max(1, slice_h - max(0, min(int(overlap), slice_h // 3)))
    segs: List[Tuple[int, int]] = []
    y = 0
    while y < h:
        y1 = min(h, y + slice_h)
        segs.append((y, y1))
        if y1 >= h:
            break
        y += step
    if len(segs) >= 2 and segs[-1][1] - segs[-1][0] < slice_h * 0.35:
        segs[-2] = (segs[-2][0], segs[-1][1])
        segs.pop()
    return segs


def _is_clipped(seg: Tuple[int, int], page_h: int, box: Tuple[int, int, int, int],
                tol: int = 3) -> bool:
    """这个框是不是正好被切片边界切断的。

    被切断的框必须丢掉：重叠区里的相邻切片会把同一行完整地看一遍，
    留下半截框会导致同一行出现两条译文。图片自己的上下边缘不算切断
    （那里本来就没有更多内容）。
    """
    y0, y1 = box[1], box[3]
    if seg[0] > 0 and y0 - seg[0] <= tol:
        return True
    if seg[1] < page_h and seg[1] - y1 <= tol:
        return True
    return False


# --------------------------------------------------------------------------
# 引擎
# --------------------------------------------------------------------------

def have_engine() -> bool:
    """引擎装没装。没装时调用方应当给出人话而不是崩。"""
    try:
        import rapidocr_onnxruntime  # noqa: F401
        import numpy  # noqa: F401
    except Exception:  # noqa: BLE001
        return False
    return True


def have_pillow() -> bool:
    try:
        from PIL import Image  # noqa: F401
    except Exception:  # noqa: BLE001
        return False
    return True


class OcrEngine:
    """RapidOCR 的包装。线程安全（引擎内部只有推理，模型加载加锁）。"""

    def __init__(self, opt: Optional[OcrOptions] = None,
                 log: Optional[Callable[[str], None]] = None) -> None:
        self.opt = opt or OcrOptions()
        self.log = log or (lambda m: None)
        self._engines: Dict[str, object] = {}
        self._lock = threading.Lock()
        self.slices_run = 0

    # -- 构造 -------------------------------------------------------------
    def _build(self, lang: str):
        try:
            from rapidocr_onnxruntime import RapidOCR
        except ImportError as e:
            raise OcrError(
                "还没装本地 OCR 引擎。装一次就能离线识别：\n"
                "  .venv/Scripts/python.exe -m pip install "
                "-i https://pypi.tuna.tsinghua.edu.cn/simple rapidocr-onnxruntime\n"
                "（直连 PyPI 会反复断流，务必带国内镜像）") from e

        kw: Dict[str, object] = {}
        # limit_type=max 且给足上限，切片就不会被二次缩小，小字号才保得住。
        # 注意：1.2.3 的 update_det_params 会直接读 det_dict['model_path']，
        # 所以传任何 det_* 都必须同时带上 det_model_path，否则 KeyError。
        if self.opt.det_limit:
            kw["det_limit_side_len"] = self.opt.det_limit
            kw["det_limit_type"] = "max"
            kw["det_model_path"] = None
        kw["min_height"] = self.opt.min_height
        kw["width_height_ratio"] = self.opt.wh_ratio
        kw["text_score"] = self.opt.text_score

        rec = self.opt.model_path(lang, download=True)
        if rec:
            kw["rec_model_path"] = rec
            self.log(f"  · 识别模型：{Path(rec).name}（语种 {lang}）")

        # 有可用 GPU 就打开 CUDA（RapidOCR 1.4 的开关是 det_use_cuda/rec_use_cuda）。
        # 没装 onnxruntime-gpu 时 use_gpu() 为假，这里一个参数都不加，行为和以前一致。
        # 检测/识别都上卡：漫画一页通常 1~3 秒，4090 上能压到 0.3 秒左右。
        try:
            import manga_gpu
            if manga_gpu.use_gpu():
                kw["det_use_cuda"] = True
                kw["rec_use_cuda"] = True
                kw["cls_use_cuda"] = True
                self.log(f"  · OCR 使用 GPU（{manga_gpu.detect().name}）")
        except Exception as e:  # noqa: BLE001
            self.log(f"  · GPU 检测跳过（{type(e).__name__}: {e}）")

        try:
            return RapidOCR(**kw)
        except Exception as e:  # noqa: BLE001
            self.log(f"  · 带参构造失败（{type(e).__name__}: {e}），退回默认配置")
            return RapidOCR()

    def engine_for(self, lang: str):
        key = self.opt.model_path(lang, download=True) or "builtin"
        with self._lock:
            eng = self._engines.get(key)
            if eng is None:
                eng = self._build(lang)
                self._engines[key] = eng
            return eng

    def warmup(self, lang: str = "") -> None:
        """提前把模型加载好。第一次加载要几秒，别让它落在第一页上。"""
        self.engine_for(lang)

    # -- 单张 -------------------------------------------------------------
    def _run(self, engine, im) -> List[LineBox]:
        import numpy as np
        out = engine(np.array(im.convert("RGB")))
        res = out[0] if isinstance(out, tuple) else out
        lines: List[LineBox] = []
        for row in res or []:
            try:
                pts, text, score = row[0], str(row[1]), float(row[2])
            except (IndexError, TypeError, ValueError):
                continue
            xs = [float(p[0]) for p in pts]
            ys = [float(p[1]) for p in pts]
            lines.append(LineBox(box=(int(min(xs)), int(min(ys)),
                                      int(max(xs)), int(max(ys))),
                                 text=text, score=score))
        return lines

    def _scan(self, im, segs: Sequence[Tuple[int, int]], engine,
              page_h: int) -> List[LineBox]:
        """按切片计划扫一遍，把坐标换算回整页、丢掉被切断的框。"""
        w = im.size[0]
        out: List[LineBox] = []
        for seg in segs:
            crop = im.crop((0, seg[0], w, seg[1]))
            try:
                for ln in self._run(engine, crop):
                    box = (ln.box[0], ln.box[1] + seg[0],
                           ln.box[2], ln.box[3] + seg[0])
                    # 被切片边界切断的框必须丢：重叠区里的相邻切片会完整看到它，
                    # 留下半截会导致同一行出现两条译文。
                    if _is_clipped(seg, page_h, box, self.opt.seam_tol):
                        continue
                    out.append(LineBox(box=box, text=ln.text, score=ln.score))
            finally:
                crop.close()
            self.slices_run += 1
        return out

    def read_lines(self, path: Path) -> Tuple[List[LineBox], Tuple[int, int], str, int]:
        """读一整页（必要时切片）。返回 (行框, 页面尺寸, 语种, 切片数)。"""
        if not have_pillow():
            raise OcrError("OCR 引擎需要 Pillow 来裁切片：pip install pillow")
        from PIL import Image

        with Image.open(path) as im:
            im.load()
            w, h = im.size
            segs = plan_slices(h, self.opt.slice_h, self.opt.slice_overlap)

            # 语种未知时先用自带的中英模型探一遍 —— 它认得拉丁字母，
            # 拿它的结果判语种就够，省掉一次额外的全页扫描。
            hint = "" if self.opt.lang == "auto" else self.opt.lang
            lines = self._scan(im, segs, self.engine_for(hint), h)
            first_text = " ".join(l.text for l in lines)

            page_lang = hint or detect_lang(first_text)

            # ---- auto 模式死锁修复 -------------------------------------
            # 中英模型认韩文会吐拉丁乱码（'kIY IooH'），detect_lang 判成 en，
            # 于是不换模型 —— 整页用错模型、翻译层再按英文编码，韩漫全崩。
            # 靠文字特征猜乱码不可靠（乱码形态千变万化），改用双模型交叉验证：
            # 韩文模型认韩文页时谚文显著增多，认英文页时正常输出 —— 谁认出的
            # 东亚字符多就信谁。只在韩文模型已下载时才交叉验证，避免纯英文
            # 用户被强制下载模型。
            rescanned = False
            if not self.opt.rec_model and not hint and page_lang not in ("ko", "ja", "zh"):
                # 真英文页第一遍置信度很高（实测 ~0.99），中英模型认韩文的乱码
                # 置信度明显低（实测 ~0.59）。低置信度才值得交叉验证，避免
                # 每张英文页都白扫一次韩文模型。
                mean_score = (sum(l.score for l in lines) / len(lines)) if lines else 1.0
                low_conf = mean_score < 0.85
                st = char_stats(first_text)
                suspicious = low_conf or suspect_cjk_misread(first_text, st)
                ko_path = self.opt.model_path("ko", download=False)
                if suspicious and ko_path and Path(ko_path).is_file():
                    try:
                        retry = self._scan(im, segs, self.engine_for("ko"), h)
                    except Exception as e:  # noqa: BLE001
                        self.log(f"  · 韩文模型交叉验证失败，保留中英识别："
                                 f"{type(e).__name__}: {e}")
                    else:
                        chosen_lang, lines = pick_better_lines("ko", lines, retry)
                        if lines is retry:
                            page_lang, rescanned = "ko", True
                            self.log("  · 自动检测：双模型交叉验证判定为韩文，已采纳韩文识别")

            # 语种明确需要专用模型（例如用户一句话都没说但 detect_lang 判出 ko），
            # 或交叉验证未覆盖的语种（ja/zh）—— 付第二次代价重扫。
            if not self.opt.rec_model and not rescanned:
                want = self.opt.model_key(page_lang) if page_lang else ""
                if want and want != self.opt.model_key(hint):
                    self.log(f"  · 语种判定为 {page_lang}，换专用识别模型重扫本页")
                    lines = self._scan(im, segs, self.engine_for(page_lang), h)
        return lines, (w, h), page_lang, len(segs)

    # -- 一页 → 块 ---------------------------------------------------------
    def read_blocks(self, path: Path, keep_sfx: bool = True) -> Tuple[str, List[OcrBlock], int]:
        """读一页并落成块。返回 (语种, 块, 切片数)。"""
        lines, _size, lang, n_slices = self.read_lines(path)
        blocks = group_lines(lines, self.opt)
        if not keep_sfx:
            blocks = [b for b in blocks if b.kind != "sfx"]
        return lang, blocks, n_slices


# --------------------------------------------------------------------------
# 离线自检
# --------------------------------------------------------------------------

def _selftest() -> int:
    """只测纯逻辑，不加载 OCR 模型、不联网。

    挑的都是「算错了会静默给出错误结论」的地方：
    聚合错会把两句话揉成一句、水印漏网会多糊一块字、
    接缝没处理会让同一行出现两条译文。
    """
    checks: List[Tuple[str, bool, object]] = []

    def box(x0, y0, w, h):
        return (x0, y0, x0 + w, y0 + h)

    def line(x0, y0, w, h, t, s=0.9):
        return LineBox(box=box(x0, y0, w, h), text=t, score=s)

    # ---- 语种 ----
    checks.append(("语种：韩文", detect_lang("안녕하세요 여러분") == "ko",
                   detect_lang("안녕하세요 여러분")))
    checks.append(("语种：英文", detect_lang("Hello there my friend") == "en",
                   detect_lang("Hello there my friend")))
    checks.append(("语种：中文", detect_lang("你好世界这是一段中文") == "zh",
                   detect_lang("你好世界这是一段中文")))
    checks.append(("语种：短噪声判不出", detect_lang("AH!") == "", detect_lang("AH!")))
    st = char_stats("안녕 Hello 你好 12!")
    checks.append(("字符统计分类正确",
                   st["hangul"] == 2 and st["latin"] == 5 and st["cjk"] == 2
                   and st["digit"] == 2 and st["punct"] == 1, st))

    # ---- 水印 ----
    for t in ("MANGA18.CLUB", "manga18.club", "www.manga18.club", "ReadMangaOnline",
              "MANGA18", "18+ONLINE", "https:",
              # 整句水印（第 317 章实测漏过的一条，翻成中文糊在图上才发现）
              "Thank you for visiting and reading Manga - Manhua - Manhwa AT"):
        checks.append((f"水印：{t!r} 命中", is_watermark(t), t))
    # "I READ MANGA" 这类**半截命中**的必须放行：漏判只是多糊一块字，
    # 误判是把真台词删掉，代价不对等
    for t in ("NOW THAT WE'RE ALL", "JUST AS I", "GOBONG", "AJUMMA...", "WH-WHAT KIND",
              "I READ MANGA", "MANGA IS FUN", "READ MANHWA EVERY DAY"):
        checks.append((f"水印：{t!r} 不误判（关键：误判会删掉真台词）", not is_watermark(t), t))
    checks.append(("水印：空串算水印", is_watermark("")))

    # ---- 交叠度量 ----
    A = box(10, 10, 100, 50)
    checks.append(("交叠：同一个框为 1.0", abs(overlap_ratio(A, A) - 1.0) < 1e-9))
    checks.append(("交叠：小框嵌大框也是 1.0（IoU 在这里只剩 0.2）",
                   abs(overlap_ratio(box(20, 20, 40, 25), A) - 1.0) < 1e-9))
    checks.append(("交叠：左右不相交为 0", overlap_ratio(A, box(200, 10, 100, 50)) == 0.0))
    checks.append(("交叠：上下不相交为 0", overlap_ratio(A, box(10, 200, 100, 50)) == 0.0))

    # ---- 去重 ----
    bad = line(380, 3267, 194, 32, "AOUMMA", 0.57)
    good = line(378, 3269, 197, 37, "AJUMMA", 0.70)
    r = dedup_lines([bad, good])
    checks.append(("去重：同一处两次只留一个", len(r) == 1, len(r)))
    checks.append(("去重：留下认得更好的那个", len(r) == 1 and r[0].text == "AJUMMA",
                   [x.text for x in r]))
    checks.append(("去重：空输入", dedup_lines([]) == []))

    # ---- 气泡聚合：这是本模块最要紧的事 ----
    bubble6 = [line(189, 3822, 321, 45, "NOW THAT", 0.83),
               line(219, 3870, 266, 43, "WE'RE ALL", 0.82),
               line(169, 3910, 341, 53, "WARMED UP", 0.79),
               line(196, 3964, 281, 46, "LET'S GET", 0.84),
               line(220, 4010, 260, 41, "DOWN TO", 0.86),
               line(174, 4051, 300, 46, "BUSINESS...", 0.91)]
    g = group_lines(bubble6)
    checks.append(("聚合：6 行台词并成 1 个块（关键）", len(g) == 1, len(g)))
    checks.append(("聚合：原文按阅读顺序拼好",
                   len(g) == 1 and g[0].text
                   == "NOW THAT WE'RE ALL WARMED UP LET'S GET DOWN TO BUSINESS...",
                   g[0].text if g else None))
    checks.append(("聚合：外框 = 各行并集",
                   len(g) == 1 and g[0].box == (169, 3822, 510, 4097),
                   g[0].box if g else None))
    checks.append(("聚合：块内置信度取最差的一行（保守）",
                   len(g) == 1 and abs(g[0].score - 0.79) < 1e-9,
                   g[0].score if g else None))

    # 不同气泡之间差 253~783px，绝不能并
    far = [bubble6[0], line(180, 4350, 300, 45, "ANOTHER BUBBLE")]
    checks.append(("聚合：相隔 253px 的两个气泡不并（关键回归）",
                   len(group_lines(far)) == 2, len(group_lines(far))))

    # 同一高度、左右并排：行距是 0，只能靠水平交叠挡住
    side = [line(60, 3000, 200, 40, "LEFT ONE"),
            line(400, 3000, 200, 40, "RIGHT ONE")]
    checks.append(("聚合：左右并排不并（行距 0，靠水平交叠挡住）",
                   len(group_lines(side)) == 2, len(group_lines(side))))

    # 大字号气泡：行距 30px 但行高 100px，还是要并
    big = [line(100, 5000, 700, 100, "BIG LINE ONE"),
           line(120, 5130, 660, 100, "BIG LINE TWO")]
    checks.append(("聚合：大字排行距 30px 仍并（阈值跟行高走）",
                   len(group_lines(big)) == 1, len(group_lines(big))))

    # 英文断词还原
    checks.append(("聚合：行尾连字符按断词还原",
                   _join_lines(["SOME-", "thing weird"]) == "SOMEthing weird",
                   _join_lines(["SOME-", "thing weird"])))
    checks.append(("聚合：普通多行只补空格",
                   _join_lines(["HELLO", "WORLD"]) == "HELLO WORLD",
                   _join_lines(["HELLO", "WORLD"])))

    # 噪声过滤
    noise = [line(10, 10, 50, 20, "x"), line(10, 100, 50, 20, "!!"),
             line(10, 200, 300, 40, "REAL LINE")]
    checks.append(("过滤：单字符与纯符号被丢掉",
                   len(group_lines(noise)) == 1
                   and group_lines(noise)[0].text == "REAL LINE",
                   [b.text for b in group_lines(noise)]))
    wm = [line(10, 10, 300, 40, "MANGA18.CLUB"), line(10, 200, 300, 40, "REAL LINE")]
    checks.append(("过滤：水印不进块", [b.text for b in group_lines(wm)] == ["REAL LINE"],
                   [b.text for b in group_lines(wm)]))
    keep_wm = group_lines(wm, OcrOptions(drop_watermark=False))
    checks.append(("过滤：水印开关可关", len(keep_wm) == 2, len(keep_wm)))
    checks.append(("过滤：全空返回空", group_lines([]) == []))

    # ---- 被拆成几段的水印（Umi 实测：MANGA18FX.COM → MANGA / 18 / FX.COM）----
    # 坐标是第 317 章第 008 页水印带的**真实值**（三段 x 区间互相重叠）。
    frag = [line(161, 4586, 148, 40, "MANGA"),
            line(301, 4576, 87, 51, "18"),
            line(384, 4585, 155, 39, "FX.COM"),
            line(120, 4800, 420, 44, "REAL DIALOGUE LINE")]
    got = [b.text for b in group_lines(frag)]
    checks.append(("水印碎片：三段拼起来是水印，整组丢掉",
                   got == ["REAL DIALOGUE LINE"], got))
    # 真台词紧挨着碎片时**不能**被连坐 —— 这条是这道判据存在的理由：
    # 拼 "AH!MANGA18" 同样命中 MANGA18，但 "AH!" 不是 MANGA18 的片段。
    near = [line(60, 4586, 95, 40, "AH!"),
            line(161, 4586, 148, 40, "MANGA"),
            line(301, 4576, 87, 51, "18"),
            line(384, 4585, 155, 39, "FX.COM")]
    got = [b.text for b in group_lines(near)]
    checks.append(("水印碎片：紧邻的真台词不被连坐", got == ["AH!"], got))
    # 另一种切法：两段。断言的是「不能靠单行 MANGA 就判水印」这条底线。
    frag2 = [line(161, 4586, 148, 40, "MANGA"),
             line(301, 4586, 250, 40, "18FX.COM"),
             line(120, 4800, 420, 44, "REAL DIALOGUE LINE")]
    got = [b.text for b in group_lines(frag2)]
    checks.append(("水印碎片：两段切法也丢掉", got == ["REAL DIALOGUE LINE"], got))
    # **单独的 MANGA 不是水印** —— 加进词表会误删 "I READ MANGA" 这类真台词。
    lone = [line(120, 4800, 200, 40, "MANGA")]
    checks.append(("水印碎片：孤立 MANGA 不算水印（防误删真台词）",
                   [b.text for b in group_lines(lone)] == ["MANGA"],
                   [b.text for b in group_lines(lone)]))
    checks.append(("水印碎片：WORD 里含 MANGA 的真台词不算水印",
                   not is_watermark("I READ MANGA ALL DAY")))
    # 同一横带上左右并排的两句真台词，拼起来不命中 → 都留着
    side = [line(100, 4800, 200, 40, "HELLO THERE"),
            line(320, 4800, 200, 40, "MY FRIEND")]
    checks.append(("水印碎片：并排真台词段不被拼掉",
                   len(group_lines(side)) == 2,
                   [b.text for b in group_lines(side)]))
    checks.append(("水印碎片：开关能关（keepwm 时碎片照留）",
                   len(group_lines(frag, OcrOptions(drop_watermark=False)))
                   > len(group_lines(frag)),
                   (len(group_lines(frag, OcrOptions(drop_watermark=False))),
                    len(group_lines(frag)))))
    # 碎片判定不吃 extra_watermarks —— 用户自定义水印也要能拼
    checks.append(("水印碎片：自定义水印词也能拼起来判",
                   len(group_lines([line(10, 10, 100, 40, "MY"),
                                    line(120, 12, 120, 40, "SITE.XYZ"),
                                    line(10, 400, 300, 40, "REAL LINE")],
                                   OcrOptions(extra_watermarks="MYSITE.XYZ"))) == 1))

    # ---- 台词 vs 画面拟声词：靠文本形状猜，实测一章里这类噪声不少 ----
    for t in ("Smack", "AHL", "haa", "HAA", "...WH-"):
        checks.append((f"类型：{t!r} 判为拟声词", guess_kind(t, 1) == "sfx", guess_kind(t, 1)))
    for t in ("HI!", "YES.", "JUST AS I THOUGHT", "WHAT ARE YOU DOING"):
        checks.append((f"类型：{t!r} 判为台词", guess_kind(t, 1) == "bubble", guess_kind(t, 1)))
    checks.append(("类型：多行一定是台词（单行才可能很短）",
                   guess_kind("haa", 2) == "bubble", guess_kind("haa", 2)))
    kinds = [b.kind for b in group_lines(
        [line(10, 10, 300, 40, "Smack"), line(10, 200, 300, 40, "REAL LINE THERE")])]
    checks.append(("类型：噪声块在 --no-sfx 下会被丢掉",
                   kinds == ["sfx", "bubble"], kinds))

    # ---- 切片 ----
    segs = plan_slices(1661, 1600, 200)
    checks.append(("切片：短图只切一段", segs == [(0, 1661)], segs))
    h = 14531
    segs = plan_slices(h, 1200, 150)
    checks.append(("切片：长图切多段", len(segs) > 5, len(segs)))
    checks.append(("切片：每段不超上限", all(b - a <= 1200 for a, b in segs)))
    checks.append(("切片：首段自 0 起、末段到底",
                   segs[0][0] == 0 and segs[-1][1] == h, (segs[0], segs[-1])))
    checks.append(("切片：相邻段无空洞（漏一段就漏字）",
                   all(b0 <= a1 for (a0, a1), (b0, b1) in zip(segs, segs[1:])), segs[:3]))
    checks.append(("切片：图高 0 不炸", isinstance(plan_slices(0, 1200, 150), list)))

    # ---- 接缝：不处理会让同一行出现两条译文 ----
    page_h = 14531
    seg = (0, 1200)
    checks.append(("接缝：贴下边的框在非末段被丢掉",
                   _is_clipped(seg, page_h, box(10, 1150, 100, 1200)), None))
    checks.append(("接缝：不在边上的框保留",
                   not _is_clipped(seg, page_h, box(10, 400, 100, 450))))
    checks.append(("接缝：图片自己的顶边不算切断",
                   not _is_clipped((0, 1200), page_h, box(10, 0, 100, 50))))
    checks.append(("接缝：图片自己的底边不算切断",
                   not _is_clipped((13000, page_h), page_h, box(10, 14481, 100, page_h))))
    checks.append(("接缝：中间段的上边算切断",
                   _is_clipped((1050, 2250), page_h, box(10, 1050, 100, 1100))))

    # ---- 模型选择：选错就会拿中英模型去认韩文，输出乱码还不报错 ----
    o = OcrOptions()
    checks.append(("模型：自动+英文用自带中英模型", o.model_key("en") == "", o.model_key("en")))
    checks.append(("模型：自动+中文用自带模型", o.model_key("zh") == "", o.model_key("zh")))
    checks.append(("模型：自动+韩文切到韩文模型", o.model_key("ko") == "korean", o.model_key("ko")))
    checks.append(("模型：韩文模型路径本地推算，不联网",
                   o.model_path("ko") == str(MODEL_DIR / "korean_PP-OCRv4_rec_infer.onnx"),
                   o.model_path("ko")))
    checks.append(("模型：显式指定语言时忽略页面判定",
                   OcrOptions(lang="korean").model_key("en") == "korean"))
    checks.append(("模型：显式 rec_model 最优先",
                   OcrOptions(rec_model="X.onnx").model_key("ko") == "X.onnx"))
    checks.append(("模型：不认识的语言给出人话错误",
                   _raises(lambda: ensure_rec_model("klingon"))))
    # 不变式：detect_lang 能返回的每一个值，都必须能落到「自带模型」或
    # REC_MODELS 里的已知模型。漏配一个就会把语种码当文件名用，报 FileNotFound。
    all_langs = ("", "zh", "en", "ko", "ja")
    orphan = [l for l in all_langs
              if o.model_key(l) and o.model_key(l) not in REC_MODELS]
    checks.append(("模型：detect_lang 的全部输出都落到已知模型（防漏配）",
                   not orphan, orphan))
    checks.append(("模型：日文短码映射到 japan 模型", o.model_key("ja") == "japan",
                   o.model_key("ja")))

    # ---- 依赖探测不能崩 ----
    checks.append(("探测：引擎可用性与 Pillow 可用性都是布尔",
                   isinstance(have_engine(), bool) and isinstance(have_pillow(), bool),
                   (have_engine(), have_pillow())))

    passed = sum(1 for c in checks if c[1])
    total = len(checks)
    print("=" * 62)
    print("  OCR 引擎自检（离线，不加载模型、不联网）")
    print("=" * 62)
    # detail 是可选的第 3 项，用 *rest 接，省得每条都写个 None
    for name, cond, *rest in checks:
        detail = rest[0] if rest else None
        mark = "√" if cond else "×"
        line_out = f"  {mark} {name}"
        if not cond and detail is not None:
            line_out += f"    <- 实际：{detail}"
        print(line_out)
    print("-" * 62)
    print(f"{passed}/{total} 项通过")
    if passed != total:
        print("失败项：")
        for name, cond, *rest in checks:
            if not cond:
                print(f"  - {name}  {rest[0] if rest else ''}")
    return 0 if passed == total else 1


def _raises(fn) -> bool:
    try:
        fn()
    except Exception:  # noqa: BLE001
        return True
    return False


def main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="本地 OCR 引擎：把漫画页读成文字块")
    ap.add_argument("target", nargs="?", help="图片或目录（不给则只跑自检）")
    ap.add_argument("--selftest", action="store_true", help="只跑离线自检")
    ap.add_argument("--lang", default="auto", help="auto|ch|korean|en|latin|japan")
    ap.add_argument("--limit", type=int, default=3)
    ap.add_argument("--dump", default="", help="把识别结果写到这个 JSON")
    args = ap.parse_args(list(argv) if argv is not None else None)

    if args.selftest or not args.target:
        return _selftest()

    target = Path(args.target)
    if not target.exists():
        print(f"路径不存在：{target}")
        return 2
    imgs = ([target] if target.is_file() else
            sorted(p for p in target.rglob("*")
                   if p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp", ".bmp")))
    if not imgs:
        print("没找到图片。")
        return 2

    try:
        eng = OcrEngine(OcrOptions(lang=args.lang), log=print)
        eng.warmup("" if args.lang == "auto" else args.lang)
    except OcrError as e:
        print(f"[x] {e}")
        return 3

    dump: List[dict] = []
    for p in imgs[: args.limit]:
        lang, blocks, _n = eng.read_blocks(p)
        print(f"\n—— {p.name}  语种 {lang or '判不出'}  {len(blocks)} 个块 ——")
        for b in blocks:
            x0, y0, x1, y1 = b.box
            print(f"  y{y0:6d} {x1-x0:4d}x{y1-y0:<4d} {b.lines}行 [{b.score:.2f}] {b.text[:70]}")
            dump.append({"file": p.name, "lang": lang, "box": list(b.box),
                         "lines": b.lines, "score": round(b.score, 3), "text": b.text})
    if args.dump:
        import json
        Path(args.dump).write_text(json.dumps(dump, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
        print(f"\n明细已写入 {args.dump}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
