#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""内置离线翻译引擎：NLLB-200 (ONNX) 把英/日/韩气泡翻成中文，全程本机、不联网。

为什么不用 torch： manga-ocr 那套 transformers+torch+NLLB 有 2.8GB，塞不进
单文件 exe。这里用 Transformers.js 导出的量化 ONNX 模型（encoder/decoder），
直接复用 exe 里已有的 onnxruntime + tokenizers，模型约 850MB、CPU 每句 2~4 秒，
即可做到「识别 + 翻译都在本机」的完整离线汉化。

模型与下载：
    models/nllb/ 下放 encoder_model_quantized.onnx、decoder_model_quantized.onnx
    （本项目实测 decoder 全程用非缓存版重喂即可，短句够快且稳）、tokenizer.json、
    sentencepiece.bpe.model、config.json。首次翻译时自动下载，走 ModelScope
    国内源（双域名互为备份）+ 可选 MANGA_TRANSLATE_MIRROR 自定义镜像。

接口契约（和 manga18_freetrans.FreeTranslator 对齐，方便 _mt_engine 直接替换）：
    LocalTranslator.translate(texts: list[str], src: str) -> list[str]

已实测质量（量化模型，greedy）：
    "Hello, this is a test."        -> 你好,这是一个测试.
    "Listen. I have something..."   -> 听着,我有重要的事情要告诉你.
    "こんにちは、今日はいい天気ですね。" -> 你好,今天天天气很好.
    "안녕하세요. 오늘 날씨가 좋네요."  -> 您好,今天天天气很好.
"""
from __future__ import annotations

import hashlib
import os
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Dict, List, Optional

PROJECT_ROOT = Path(__file__).resolve().parent

# 模型仓库：Transformers.js 的 NLLB-600M ONNX 版，已镜像到 ModelScope
REPO = "Xenova/nllb-200-distilled-600M"
REV = "master"
# 需要的模型文件（文件名 -> 用途）
FILES = (
    "config.json",
    "tokenizer.json",
    "sentencepiece.bpe.model",
    "onnx/encoder_model_quantized.onnx",
    "onnx/decoder_model_quantized.onnx",
)
# 每个文件的最低合法字节数。config.json 只有 873B、tokenizer.json 也远小于 1KB，
# 所以不能用统一的 1024 门槛——否则第一个文件就会被误判“文件过小”而永远下不下来。
MIN_BYTES = {
    "config.json": 200,
    "tokenizer.json": 1024,
    "sentencepiece.bpe.model": 1024,
    "onnx/encoder_model_quantized.onnx": 1024 * 1024,
    "onnx/decoder_model_quantized.onnx": 1024 * 1024,
}

# NLLB 语言标签 -> token id（由 tokenizer 动态取，这里只记映射）
SRC_LANG = {
    "en": "eng_Latn", "eng": "eng_Latn",
    "ja": "jpn_Jpan", "jp": "jpn_Jpan", "jpn": "jpn_Jpan",
    "ko": "kor_Hang", "kr": "kor_Hang", "kor": "kor_Hang",
    "zh": "zho_Hans", "zh-cn": "zho_Hans", "ch": "zho_Hans",
}
TGT_LANG = "zho_Hans"
DECODER_START = 2       # </s>，也是 EOS
MAX_TOKENS = 96         # 气泡短句，够用


class TranslateError(RuntimeError):
    """离线翻译链路的可预期错误。"""


def _resolve_model_dir() -> Path:
    """模型目录：源码运行时放项目里，打包后放 exe 同目录。"""
    env = os.environ.get("MANGA_TRANSLATE_MODELS", "").strip()
    if env:
        return Path(env).expanduser()
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "models" / "nllb"
    return PROJECT_ROOT / "models" / "nllb"


MODEL_DIR = _resolve_model_dir()


def _source_tag(src: str, sample: str = "") -> str:
    """把调用方给的语种映射到 NLLB 标签。

    旧版任何不认识的值（最常见的是 "auto"）都当英文处理，韩文气泡于是被
    按 eng_Latn 编码再翻中文，出来的基本是乱码。现在按文本里的文字自己判：
    谚文 → kor_Hang，假名 → jpn_Jpan，汉字 → zho_Hans，其它才回英文。
    """
    tag = SRC_LANG.get((src or "").strip().lower())
    if tag:
        return tag
    if any("\uac00" <= c <= "\ud7af" or "\u1100" <= c <= "\u11ff" for c in sample):
        return SRC_LANG["ko"]
    if any("\u3040" <= c <= "\u30ff" for c in sample):
        return SRC_LANG["ja"]
    if any("\u4e00" <= c <= "\u9fff" for c in sample):
        return SRC_LANG["zh"]
    return SRC_LANG["en"]


def _url_candidates(rel: str) -> List[str]:
    """国内多源：ModelScope 双域名 + 可选自定义镜像。"""
    urls = [
        f"https://www.modelscope.cn/models/{REPO}/resolve/{REV}/{rel}",
        f"https://modelscope.cn/models/{REPO}/resolve/{REV}/{rel}",
    ]
    custom = os.environ.get("MANGA_TRANSLATE_MIRROR", "").strip().rstrip("/")
    if custom:
        urls.append(f"{custom}/{REPO}/resolve/{REV}/{rel}")
    seen: set = set()
    out: List[str] = []
    for u in urls:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def _download_one(rel: str, log, on_bytes=None) -> Path:
    """下载单个模型文件（多源回退 + HTTP Range 断点续传 + 大小校验）。

    断点续传：已下载的字节留在 `.part` 里，重跑时带 `Range: bytes=N-` 只补剩余，
    断网/取消后不会从头再来。换源时保留 `.part`（同一文件各镜像字节一致）。

    on_bytes(done, total)：字节级进度回调，total 为 0 表示服务端没给总长。
    """
    dst = MODEL_DIR / rel
    tmp = dst.with_suffix(dst.suffix + ".part")
    # 已有非空文件就跳过（二次运行、换版本都不重下）
    if dst.is_file() and dst.stat().st_size >= MIN_BYTES.get(rel, 1024):
        if on_bytes:
            n = dst.stat().st_size
            on_bytes(n, n)
        return dst
    dst.parent.mkdir(parents=True, exist_ok=True)
    min_bytes = MIN_BYTES.get(rel, 1024)
    errors: List[str] = []
    for src_url in _url_candidates(rel):
        for attempt in range(1, 3):
            done = tmp.stat().st_size if tmp.is_file() else 0
            # 记录续传起点：从已下载字节继续，而不是覆盖
            mode = "ab" if done > 0 else "wb"
            headers = {"User-Agent": "manga18/1.0"}
            if done > 0:
                headers["Range"] = f"bytes={done}-"
                log(f"  · 续传 {rel}：已有 {done/1024/1024:.1f} MB，从断点继续")
            try:
                req = urllib.request.Request(src_url, headers=headers)
                with urllib.request.urlopen(req, timeout=180) as resp, open(tmp, mode) as fh:
                    code = getattr(resp, "status", 200)
                    # 服务端忽略 Range 返回 200：它从 0 重发，必须从头写，否则文件错乱
                    if code == 200 and done > 0:
                        fh.seek(0)
                        fh.truncate()
                        done = 0
                    # 总长：206 用 Content-Range 的 total，200 用 Content-Length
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
                        chunk = resp.read(1 << 18)
                        if not chunk:
                            break
                        fh.write(chunk)
                        done += len(chunk)
                        if on_bytes:
                            on_bytes(done, total)
                size = tmp.stat().st_size
                if size < min_bytes:
                    errors.append(
                        f"{src_url.split('/')[2]} 第{attempt}次：文件过小"
                        f"({size}B < {min_bytes}B)")
                    continue
                tmp.replace(dst)
                log(f"  · 下载 {rel} ({size/1024/1024:.1f} MB)")
                return dst
            except (urllib.error.URLError, OSError, TimeoutError) as e:
                # 网络中断：.part 保留，下次从这里续
                errors.append(f"{src_url.split('/')[2]} 第{attempt}次：{type(e).__name__}: {e}")
    # 注意：这里不删 .part —— 即使全部源失败，也要保留已下载字节供下次续传
    raise TranslateError(
        f"下载离线翻译模型 {rel} 失败（已试国内镜像，进度保留在 .part，下次续传）：\n  "
        + "\n  ".join(errors))


def ensure_models(log=None, on_progress=None) -> bool:
    """确保所有翻译模型就位。失败返回 False，不抛异常（交给调用方降级）。

    on_progress(done_bytes, total_bytes, index, count, rel)：整体进度（跨文件汇总）。
    """
    log = log or (lambda m: None)
    # 各文件真实大小（探测自 ModelScope，用于跨文件汇总总量）
    sizes = {"config.json": 873, "tokenizer.json": 17_331_224,
             "sentencepiece.bpe.model": 4_852_054,
             "onnx/encoder_model_quantized.onnx": 419_120_483,
             "onnx/decoder_model_quantized.onnx": 470_533_055}
    grand_total = sum(sizes.get(f, 0) for f in FILES)
    try:
        for i, rel in enumerate(FILES, 1):
            base = sum(sizes.get(f, 0) for f in FILES[:i - 1])

            def _cb(done, total, _rel=rel, _i=i, _base=base):
                if on_progress:
                    # 单文件 total 未知时用预估大小兜底，保证进度条不倒退
                    t = total or sizes.get(_rel, 0)
                    on_progress(_base + done, grand_total, _i, len(FILES), _rel)

            _download_one(rel, log, on_bytes=_cb)
        return True
    except TranslateError as e:
        log(f"  ! 离线翻译模型准备失败：{str(e).splitlines()[0]}")
        return False


def models_ready() -> bool:
    """模型是否齐全（不联网）。"""
    return all((MODEL_DIR / rel).is_file() and (MODEL_DIR / rel).stat().st_size > 0
               for rel in FILES)


def have_engine() -> bool:
    """推理依赖是否齐全。"""
    try:
        import onnxruntime  # noqa: F401
        import numpy  # noqa: F401
        import tokenizers  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


class LocalTranslator:
    """NLLB 离线翻译器。接口对齐 FreeTranslator：translate(texts, src) -> list[str]。"""

    def __init__(self, log: Optional[Callable[[str], None]] = None,
                 auto_download: bool = True) -> None:
        self.log = log or (lambda m: None)
        self.auto_download = auto_download
        self._lock = threading.Lock()
        self._tk = None
        self._enc = None
        self._dec = None
        self._tgt_id = None

    # -- 加载 ------------------------------------------------------------
    def _ensure_ready(self) -> bool:
        if self._dec is not None:
            return True
        with self._lock:
            if self._dec is not None:
                return True
            if not have_engine():
                self.log("  ! 缺推理依赖（onnxruntime / numpy / tokenizers）")
                return False
            if not models_ready():
                if not self.auto_download:
                    self.log("  ! 离线翻译模型未下载")
                    return False
                self.log("首次离线翻译：正在下载 NLLB 模型（约 850MB，国内镜像）…")
                if not ensure_models(self.log):
                    return False
            try:
                import numpy as np  # noqa: F401
                import onnxruntime as ort
                from tokenizers import Tokenizer
                import manga_gpu
                opts = ort.SessionOptions()
                opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
                # 有可用 GPU 就把 CUDA 放第一位；没装 onnxruntime-gpu 时这里
                # 返回的只有 CPU，和以前行为一致。显存上限默认不限（NLLB-600M
                # 量化后约 1.2GB），可用 MANGA_NLLB_GPU_MEM_MB 给共享卡留余量。
                try:
                    mem = int(os.environ.get("MANGA_NLLB_GPU_MEM_MB") or 0)
                except ValueError:
                    mem = 0
                providers = manga_gpu.onnx_providers(gpu_mem_limit_mb=mem)
                if not manga_gpu.use_gpu():
                    opts.intra_op_num_threads = manga_gpu.cpu_threads(8)
                self._tk = Tokenizer.from_file(str(MODEL_DIR / "tokenizer.json"))
                enc_path = str(MODEL_DIR / "onnx" / "encoder_model_quantized.onnx")
                dec_path = str(MODEL_DIR / "onnx" / "decoder_model_quantized.onnx")
                try:
                    self._enc = ort.InferenceSession(enc_path, opts, providers=providers)
                    self._dec = ort.InferenceSession(dec_path, opts, providers=providers)
                except Exception as e:  # noqa: BLE001
                    # CUDA EP 建会话失败（cuDNN 版本不匹配最常见）不该让整章崩：
                    # 退回 CPU 继续翻，只在日志里说清楚。
                    if manga_gpu.use_gpu():
                        self.log(f"  ! GPU 会话创建失败（{type(e).__name__}: {e}），改用 CPU")
                        self._enc = ort.InferenceSession(enc_path, opts,
                                                         providers=["CPUExecutionProvider"])
                        self._dec = ort.InferenceSession(dec_path, opts,
                                                         providers=["CPUExecutionProvider"])
                    else:
                        raise
                self._tgt_id = self._tk.token_to_id(TGT_LANG)
                self.log(f"  · 离线翻译引擎就绪（NLLB-600M ONNX → {TGT_LANG}）"
                         f" · {manga_gpu.describe()}")
                return True
            except Exception as e:  # noqa: BLE001
                self.log(f"  ! 加载离线翻译模型失败：{type(e).__name__}: {e}")
                return False

    # -- 翻译 ------------------------------------------------------------
    def translate(self, texts: List[str], src: str = "auto") -> List[str]:
        """把一组气泡文本翻成中文。失败的那条返回原文，绝不返回空串。"""
        if not texts:
            return []
        if not self._ensure_ready():
            return list(texts)
        import numpy as np
        src_given = (src or "").strip().lower()
        out: List[str] = []
        for text in texts:
            src_tag = _source_tag(src_given, text)
            if not text or not text.strip():
                out.append(text)
                continue
            # 已是中文就原样返回
            if any("\u4e00" <= ch <= "\u9fff" for ch in text):
                out.append(text)
                continue
            try:
                out.append(self._translate_one(text, src_tag, np))
            except Exception as e:  # noqa: BLE001
                self.log(f"  ! 离线翻译失败（{text[:20]}…）：{type(e).__name__}: {e}")
                out.append(text)
        return out

    def _translate_one(self, text: str, src_tag: str, np) -> str:
        ids = self._tk.encode(text).ids
        if not ids or ids[0] != self._tk.token_to_id(src_tag):
            ids = [self._tk.token_to_id(src_tag)] + ids
        inp = np.array([ids], dtype=np.int64)
        amask = np.ones_like(inp)
        hs = self._enc.run(None, {"input_ids": inp, "attention_mask": amask})[0]
        # decoder 起始 = </s>，随后强制目标语言标签作为第一个生成 token
        seq = [DECODER_START, self._tgt_id]
        gen: List[int] = []
        for _ in range(MAX_TOKENS):
            logits = self._dec.run(None, {
                "encoder_attention_mask": amask,
                "input_ids": np.array([seq], dtype=np.int64),
                "encoder_hidden_states": hs,
            })[0]
            nxt = int(np.argmax(logits[0, -1]))
            if nxt == DECODER_START:  # EOS
                break
            gen.append(nxt)
            seq.append(nxt)
        return self._tk.decode(gen, skip_special_tokens=True).strip() or text

    def flush(self) -> None:
        """对齐 FreeTranslator 接口。离线翻译不落盘缓存，无需操作。"""
        return None

    def summary(self) -> str:
        return "离线翻译：NLLB-200-600M (ONNX)" if self._dec is not None else ""


def _self_test() -> bool:
    """离线可跑的逻辑自检（不下载大模型）。"""
    checks: List[tuple] = []

    def ok(name, cond):
        checks.append((name, bool(cond)))

    ok("源语言映射 en", SRC_LANG["en"] == "eng_Latn")
    ok("源语言映射 ja", SRC_LANG["ja"] == "jpn_Jpan")
    ok("源语言映射 ko", SRC_LANG["ko"] == "kor_Hang")
    ok("目标语言 zh", TGT_LANG == "zho_Hans")
    ok("模型文件清单完整", len(FILES) == 5 and
       "onnx/encoder_model_quantized.onnx" in FILES and
       "onnx/decoder_model_quantized.onnx" in FILES and
       "tokenizer.json" in FILES)
    cands = _url_candidates(FILES[0])
    ok("国内多源（>=2）", len(cands) >= 2 and "modelscope.cn" in cands[0])
    # 不下载时 models_ready/have_engine 都是布尔
    ok("models_ready 布尔", isinstance(models_ready(), bool))
    ok("have_engine 布尔", isinstance(have_engine(), bool))
    bad = len(checks) - sum(1 for _, c in checks if c)
    for name, cond in checks:
        print(f"  {'√' if cond else '×'} {name}")
    print("-" * 46)
    print(f"{sum(1 for _, c in checks if c)}/{len(checks)} 项通过")
    return bad == 0


if __name__ == "__main__":
    if "--self-test" in sys.argv or not models_ready():
        sys.exit(0 if _self_test() else 1)
    tr = LocalTranslator(log=print)
    sample = ["Hello, this is a test.", "こんにちは", "안녕하세요"]
    for s, t in zip(sample, tr.translate(sample, "auto")):
        print(f"  {s} -> {t}")
