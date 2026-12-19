#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""韩漫翻译流水线 v3.2 —— 整页检测 / 双 OCR / 字形级擦除 / 中文排版（全 CPU）。

来源：`韩漫翻译流水线-v3.2-方案与源码`（pipeline_v3.py，833 行脚本）。这里把它
整理成站点可用的**引擎模块**：路径全部可配、模型可缺（缺了给人话提示并允许
降级）、页内阶段不再落盘 JSON，而是「一页进 → 一页出」。

七个阶段（执行顺序 1 → 0 → 2 → 3 → 4 → 5 → 6）：

  1 布局检测   RT-DETR-v2 int8（ogkalu/comic-text-and-bubble-detector）
               整图 + 纵向分块(tile 640 / stride 512) 合并，NMS + text_bubble 优先
  0 OCR 前处理 双三次插值 2x（只作用于检测框裁图，替代 RealESRGAN）
  2 行分割     manga_det_v0.2.onnx（DBNet 行检测），横排按相邻行中线切分 +
               水平 pad 35%，竖排旋转 90°；text_free 不切行、长边外扩 35%
  3 韩文 OCR   气泡内 → Qota-OCR（ONNX CTC）
               气泡外(text_free，艺术字/拟声词) → Manga-ft v1.1（PaddleOCR-VL 微调 VLM）
               读不出 ≥2 音节则回退/丢弃；低置信框用 1x/3x 裁图复读取音节更多者
  4 翻译       站点自己的翻译链（LLM / NLLB / 免费接口）或 Tri-1.8B（可选）
               带韩文有效性门控、指令污染过滤、重复检测、拟声词词典
  5 原文擦除   气泡内：墨迹 mask + TELEA
               text_free：SAM ViT-B 多 prompt 字形级 mask + LaMa 512 分块修复
               （颜色校正 + 羽化）；SAM 失败/实心长句回退笔画级 mask，绝不整框矩形擦除
  6 中文排版   Noto Sans CJK 自动字号 / 换行 / 居中 / 描边

模型目录（默认 `src/../models/v3`，可用 MANGA_V3_MODEL_DIR 覆盖）：

    ogkalu_v4/detector_int8.onnx    检测（必需，44 MB）
    ppocr_v6/manga_det_v0.2.onnx    行分割 / 词框（必需，1.8 MB）
    qota_ocr/model.onnx             气泡 OCR（必需，27 MB）
    qota_ocr/preprocessor_config.json
    manga_ft/v1.1/                  Manga-ft VLM（可选，1.6 GB；缺了 text_free 回退 Qota）
    sam/sam_vit_b.pth               SAM ViT-B（可选，375 MB；缺了擦除回退墨迹/笔画 mask）
    lama/lama_fp32.onnx             LaMa（可选，208 MB；缺了回退 TELEA）
    tri18b/                         Tri-1.8B（可选，7.2 GB；只有 v3_translate=tri 才用）

命令行：

    python3 src/manga_v3.py status          # 看模型齐不齐、缺哪些
    python3 src/manga_v3.py download all    # 下载全部模型（含可选）
    python3 src/manga_v3.py download core   # 只下必需三个（约 73 MB）
    python3 src/manga_v3.py download ft sam lama
    python3 src/manga_v3.py test 图片.png   # 单页跑检测+OCR+翻译占位+擦除+排版

站点接入见 `manga18_translate.py` 的 `engine=v3`（`Translator._ask_page_v3` /
`_v3_render_page`），以及 `webapp.py` 的 `/api/health`、`/api/models`。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

try:  # 站点 webapp 精简镜像可能没装 cv2/numpy：只影响 v3 引擎，不拖垮导入
    import cv2
    import numpy as np
except Exception as _e:  # noqa: BLE001
    cv2 = None  # type: ignore[assignment]
    np = None  # type: ignore[assignment]
    _IMPORT_ERR: Optional[str] = f"{type(_e).__name__}: {_e}"
else:
    _IMPORT_ERR = None

PROJECT_ROOT = Path(__file__).resolve().parent


def _transformers_version() -> tuple:
    """当前 transformers 版本号元组（取不到按 0,0,0）。"""
    try:
        import importlib.metadata as md
        ver = md.version("transformers")
        return tuple(int(x) for x in re.findall(r"\d+", ver)[:3]) or (0, 0, 0)
    except Exception:  # noqa: BLE001
        return (0, 0, 0)


def _from_pretrained_compat(loader, model_dir: str, *, dtype, **kwargs):
    """兼容 transformers 新旧版本的 dtype 参数名。

    transformers 5.x 用 ``dtype``；4.x 只认 ``torch_dtype``。按已装版本先选
    正确参数名，避免先拿错参数把大权重加载一遍再 TypeError；同时保留兜底。
    """
    ver = _transformers_version()
    order = (("dtype", "torch_dtype") if ver >= (5, 0, 0)
             else ("torch_dtype", "dtype"))
    last: Optional[Exception] = None
    for i, key in enumerate(order):
        kw = dict(kwargs)
        kw[key] = dtype
        try:
            return loader.from_pretrained(model_dir, **kw)
        except (TypeError, ValueError) as e:
            last = e
            msg = str(e)
            if i + 1 < len(order) and (key in msg or "unexpected keyword" in msg):
                continue
            raise
    if last is not None:
        raise last


def _jinja2_version() -> tuple:
    """当前安装的 jinja2 版本（只取数字段）；没装/读不到返回空元组。"""
    try:
        import importlib.metadata as _md
        raw = _md.version("jinja2")
    except Exception:  # noqa: BLE001
        return ()
    nums = []
    for part in raw.split(".")[:3]:
        digits = "".join(ch for ch in part if ch.isdigit())
        if not digits:
            break
        nums.append(int(digits))
    return tuple(nums)


def _check_manga_ft_runtime() -> None:
    """Manga-ft v1.1 使用 transformers 原生 PaddleOCR-VL（config 由 5.26 生成）。"""
    ver = _transformers_version()
    if ver < (5, 26, 0):
        s = ".".join(str(x) for x in ver) if any(ver) else "未安装"
        raise RuntimeError(
            f"当前 transformers {s} 不支持 Manga-ft v1.1（需要 >=5.26.0，"
            f"原生 PaddleOCR-VL 架构；旧版缺 configuration_paddleocr_vl.py）")
    # transformers 5.26 的 apply_chat_template 需要 jinja2>=3.1.6；
    # 基础镜像里若是旧版（3.1.5），每页都会 ImportError 退回 RapidOCR。
    jv = _jinja2_version()
    if jv and jv < (3, 1, 6):
        s = ".".join(str(x) for x in jv)
        raise RuntimeError(
            f"当前 jinja2 {s} 过旧，Manga-ft v1.1 聊天模板需要 >=3.1.6"
            f"（pip install -U 'jinja2>=3.1.6'）")


# --------------------------------------------------------------------------
# 模型目录与清单
# --------------------------------------------------------------------------
DET_REL = "ogkalu_v4/detector_int8.onnx"
MD_REL = "ppocr_v6/manga_det_v0.2.onnx"
QOTA_ONNX_REL = "qota_ocr/model.onnx"
QOTA_CFG_REL = "qota_ocr/preprocessor_config.json"
FT_REL = "manga_ft/v1.1"
SAM_REL = "sam/sam_vit_b.pth"
LAMA_REL = "lama/lama_fp32.onnx"
TRI_REL = "tri18b"

HF = "https://huggingface.co"
_FT_BASE = f"{HF}/sorryhyun/paddleocr-vl-1.8-manga-ft/resolve/main/v1.1"
_TRI_BASE = f"{HF}/trillionlabs/Tri-1.8B-Translation/resolve/main"

# mid -> 规格。required=False 的缺失时自动降级（不报错，只在日志里说明）。
MODEL_SPECS: Dict[str, Dict] = {
    "det": {
        "name": "布局检测 RT-DETR-v2 int8",
        "desc": "找气泡 / 气泡内文字 / 气泡外艺术字三个类别的框（ogkalu）。",
        "size": 43_800_000, "required": True,
        "files": [("ogkalu_v4/detector_int8.onnx",
                   f"{HF}/ogkalu/comic-text-and-bubble-detector/resolve/main/detector_int8.onnx",
                   40_000_000)],
    },
    "md": {
        "name": "行分割 / 词框 DBNet（manga_det_v0.2）",
        "desc": "气泡内切文本行、text_free 找词框，也用于擦除时定位字形。",
        "size": 1_800_000, "required": True,
        "files": [("ppocr_v6/manga_det_v0.2.onnx",
                   f"{HF}/ogkalu/ppocr-v6-onnx/resolve/main/manga_det_v0.2.onnx",
                   1_000_000)],
    },
    "qota": {
        "name": "气泡 OCR Qota-OCR（ONNX）",
        "desc": "气泡内韩文识别，带词间空格（PP-OCRv6 + 韩文增训）。",
        "size": 27_000_000, "required": True,
        "files": [("qota_ocr/model.onnx",
                   f"{HF}/atonlee/Qota-OCR/resolve/main/onnx/model.onnx", 20_000_000),
                  ("qota_ocr/preprocessor_config.json",
                   f"{HF}/atonlee/Qota-OCR/resolve/main/preprocessor_config.json", 500)],
    },
    "ft": {
        "name": "艺术字 / 拟声词 OCR（Manga-ft v1.1）",
        "desc": "PaddleOCR-VL 微调 VLM，读气泡外的拟声词与艺术字。可选：缺了回退 Qota。",
        "size": 1_636_000_000, "required": False,
        "files": [(f"{FT_REL}/{f}", f"{_FT_BASE}/{f}", sz) for f, sz in (
            ("chat_template.jinja", 100), ("config.json", 100),
            ("generation_config.json", 50), ("model.safetensors", 1_500_000_000),
            ("processor_config.json", 100), ("tokenizer.json", 5_000_000),
            ("tokenizer_config.json", 100))],
    },
    "sam": {
        "name": "字形级分割 SAM ViT-B",
        "desc": "只圈出拟声词字形像素，保护底下的插画不被整块抹掉。可选：缺了回退墨迹 mask。",
        "size": 375_000_000, "required": False,
        "files": [("sam/sam_vit_b.pth",
                   "https://dl.fbaipublicfiles.com/segment_anything/sam_vit_b_01ec64.pth",
                   300_000_000)],
    },
    "lama": {
        "name": "背景修复 LaMa（ONNX fp32）",
        "desc": "补全擦除后的插画背景（带颜色校正）。可选：缺了回退 OpenCV TELEA。",
        "size": 208_000_000, "required": False,
        "files": [("lama/lama_fp32.onnx",
                   f"{HF}/Carve/LaMa-ONNX/resolve/main/lama_fp32.onnx", 200_000_000)],
    },
    "tri": {
        "name": "翻译 Tri-1.8B（本机 bf16）",
        "desc": "v3.2 原方案翻译模型。可选：站点一般直接用 LLM / NLLB，不需要它。",
        "size": 7_237_000_000, "required": False,
        "files": [(f"{TRI_REL}/{f}", f"{_TRI_BASE}/{f}", sz) for f, sz in (
            ("chat_template.jinja", 100),
            ("config.json", 100), ("generation_config.json", 50),
            ("model-00001-of-00002.safetensors", 4_988_000_000),
            ("model-00002-of-00002.safetensors", 2_249_000_000),
            ("model.safetensors.index.json", 100), ("special_tokens_map.json", 50),
            ("tokenizer.json", 9_000_000), ("tokenizer_config.json", 100))],
    },
}

CORE_MODELS = [m for m, s in MODEL_SPECS.items() if s["required"]]


class V3Error(RuntimeError):
    """v3.2 引擎错误（缺模型 / 缺依赖 / 读图失败），消息可直接展示给用户。"""


def resolve_model_dir(explicit: str = "") -> Path:
    """模型目录：显式参数 > MANGA_V3_MODEL_DIR / MANGA_V3_MODELS > 默认。"""
    if explicit and str(explicit).strip():
        return Path(str(explicit)).expanduser()
    env = (os.environ.get("MANGA_V3_MODEL_DIR")
           or os.environ.get("MANGA_V3_MODELS") or "").strip()
    if env:
        return Path(env).expanduser()
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "models" / "v3"
    return PROJECT_ROOT / "models" / "v3"


# --------------------------------------------------------------------------
# 模型下载（与 manga18_ocr 同款：多源回退 + .part 断点续传）
# --------------------------------------------------------------------------
def _url_candidates(url: str) -> List[str]:
    """HuggingFace 链接 → 三源候选（HF / 魔塔国际 / 魔塔国内，用户可选首选源）。

    v3 模型原生在 HuggingFace（auto 模式下 HF 排最前）。SAM 的非 HF 直链
    （dl.fbaipublicfiles.com）原样保留——魔塔/镜像上未必有同款文件，不乱改。
    首选源由 MANGA_MODEL_SOURCE 决定；MANGA_V3_MIRROR 作补充镜像。
    """
    import model_sources as ms
    m = re.match(r"https?://huggingface\.co/(.+?)/resolve/([^/]+)/(.+)$", url)
    if m:
        repo, rev, path = m.group(1), m.group(2), m.group(3)
        return ms.candidates(
            repo, rev, path,
            native=ms.HF,
            custom_mirror=os.environ.get("MANGA_V3_MIRROR", ""),
        )
    # 非 HF 链接（如 SAM 直链）：原样返回，仅保留自定义镜像作补充
    out = [url]
    custom = (os.environ.get("MANGA_V3_MIRROR") or "").strip().rstrip("/")
    if custom and url.startswith("https://huggingface.co/"):
        out.append(f"{custom}/{url[len('https://huggingface.co/'):]}")
    seen, uniq = set(), []
    for u in out:
        if u not in seen:
            seen.add(u)
            uniq.append(u)
    return uniq


def model_state(mid: str, model_dir: str = "") -> Dict:
    """单个模型是否就绪 + 已占字节（给 webapp 模型管理用）。"""
    spec = MODEL_SPECS.get(mid)
    if not spec:
        return {"ready": False, "bytes": 0}
    root = resolve_model_dir(model_dir)
    got, ok = 0, True
    for rel, _url, min_sz in spec["files"]:
        p = root / rel
        if p.is_file() and p.stat().st_size >= min_sz:
            got += p.stat().st_size
        else:
            ok = False
            if p.is_file():
                got += p.stat().st_size
    return {"ready": ok, "bytes": got}


def _download_file(dst: Path, url: str, min_bytes: int,
                   log: Callable[[str], None],
                   on_bytes: Optional[Callable[[int, int], None]] = None) -> None:
    """下载一个文件到 dst（.part 续传 + 镜像回退 + 最低大小校验）。"""
    if dst.is_file() and dst.stat().st_size >= min_bytes:
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + ".part")
    errors: List[str] = []
    for src in _url_candidates(url):
        for attempt in range(1, 3):
            done = tmp.stat().st_size if tmp.is_file() else 0
            mode = "ab" if done > 0 else "wb"
            headers = {"User-Agent": "manga-v3/1.0"}
            if done > 0:
                headers["Range"] = f"bytes={done}-"
            try:
                req = urllib.request.Request(src, headers=headers)
                with urllib.request.urlopen(req, timeout=120) as resp, open(tmp, mode) as fh:
                    code = getattr(resp, "status", 200)
                    if code == 200 and done > 0:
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
                if tmp.stat().st_size < min_bytes:
                    errors.append(f"{src.split('/')[2]} 第 {attempt} 次：文件不完整"
                                  f"（{tmp.stat().st_size} < {min_bytes}）")
                    tmp.unlink(missing_ok=True)
                    continue
                tmp.replace(dst)
                return
            except (urllib.error.URLError, OSError, TimeoutError) as e:  # noqa: PERF203
                errors.append(f"{src.split('/')[2]} 第 {attempt} 次：{type(e).__name__}: {e}")
    raise V3Error(
        f"下载 {dst.name} 失败（进度保留在 .part，下次续传）：\n  " + "\n  ".join(errors) +
        f"\n可手动下载后放到 {dst.parent}：\n  {url}")


def ensure_model(mid: str, model_dir: str = "",
                 log: Optional[Callable[[str], None]] = None,
                 on_bytes: Optional[Callable[[int, int], None]] = None) -> bool:
    """确保某个模型的文件齐全，缺的自动下。返回是否就绪。"""
    spec = MODEL_SPECS.get(mid)
    if not spec:
        raise V3Error(f"不认识的模型：{mid}（可选：{'、'.join(MODEL_SPECS)}）")
    log = log or (lambda m: None)
    root = resolve_model_dir(model_dir)
    st = model_state(mid, str(root))
    if st["ready"]:
        log(f"  · {spec['name']} 已就绪")
        return True
    total_all = sum(sz for _r, _u, sz in spec["files"])
    base_done = 0
    for rel, url, min_sz in spec["files"]:
        dst = root / rel
        if dst.is_file() and dst.stat().st_size >= min_sz:
            base_done += dst.stat().st_size
            continue
        log(f"  · 下载 {spec['name']}：{rel}")

        def prog(done: int, total: int, _base: int = base_done) -> None:
            if on_bytes:
                on_bytes(_base + done, total_all)

        _download_file(dst, url, min_sz, log, prog)
        base_done += dst.stat().st_size
    return model_state(mid, str(root))["ready"]


# --------------------------------------------------------------------------
# 纯函数：检测 / 行分割 / OCR 预处理
# --------------------------------------------------------------------------
NAMES = {0: "bubble", 1: "text_bubble", 2: "text_free"}
THR_FREE_HI = 0.15          # text_free 高置信阈值；0.08~0.15 的低置信框要 Manga-ft 复核
FT_PAD = 0.35               # text_free 裁图长边外扩比例（最小 40px）
FT_PROMPT = "OCR:"
IMAGENET_MEAN = np.array([0.485, 0.456, 0.406], np.float32) if np is not None else None
IMAGENET_STD = np.array([0.229, 0.224, 0.225], np.float32) if np is not None else None


def _prep(im):
    """BGR -> 归一化 NCHW float32（ImageNet 均值方差，BGR->RGB）。"""
    r = im[:, :, ::-1].astype(np.float32) / 255.0
    r = (r - IMAGENET_MEAN) / IMAGENET_STD
    return r.transpose(2, 0, 1)[None, ...]


def detect_tiled(so, img, tile: int = 640, stride: int = 512,
                 thr_free: float = 0.08, thr_bub: float = 0.5) -> List[Dict]:
    """RT-DETR-v2 整图 + 纵向分块检测，NMS + text_bubble 优先 + 碎片框清理。

    返回 [{cls, cls_name, score, low, box:[x1,y1,x2,y2]}]，按 (y, x) 排序。
    `so` 只要求实现 onnxruntime 的 `run(None, {'images':..., 'orig_target_sizes':...})`，
    因此单测里可以塞一个假的 session。
    """
    H, W = img.shape[:2]
    dets: List[Dict] = []

    def add(l, s, box, y_off=0, clip_h=None):
        l = int(l)
        s = float(s)
        if s < (thr_free if l == 2 else thr_bub):
            return
        x1, y1, x2, y2 = [int(v) for v in box]
        ch = clip_h if clip_h is not None else H
        x1 = max(0, x1)
        x2 = min(W, x2)
        y1 = max(0, y1)
        y2 = min(ch, y2)
        if x2 - x1 < 6 or y2 - y1 < 6:
            return
        if l == 2:      # text_free：滤掉退化框（窄条/全宽条带）
            bw, bh = x2 - x1, y2 - y1
            if min(bw, bh) < 20:
                return
            if s < THR_FREE_HI and max(bw, bh) / max(1, min(bw, bh)) > 6:
                return
        dets.append({"cls": l, "cls_name": NAMES[l], "score": round(s, 2),
                     "low": bool(l == 2 and s < THR_FREE_HI),
                     "box": [x1, y1 + y_off, x2, y2 + y_off]})

    # 1) 整图检测：长框完整，避免跨块切断
    r0 = cv2.resize(img, (640, 640))
    L0, B0, S0 = so.run(None, {"images": _prep(r0),
                               "orig_target_sizes": np.array([[W, H]], np.int64)})
    for l, b, s in zip(L0[0], B0[0], S0[0]):
        add(l, s, b)

    # 2) 纵向分块：提高小字/拟声词置信度
    for y0 in range(0, H, stride):
        t = img[y0:y0 + tile]
        if t.shape[0] < 64:
            break
        th, tw = t.shape[:2]
        r = cv2.resize(t, (640, 640))
        L, B, S = so.run(None, {"images": _prep(r),
                                "orig_target_sizes": np.array([[tw, th]], np.int64)})
        for l, b, s in zip(L[0], B[0], S[0]):
            add(l, s, b, y_off=y0, clip_h=th)
        if y0 + tile >= H:
            break

    # 3) NMS（同类 IoU>0.5，用较小框面积做分母）
    dets.sort(key=lambda d: -d["score"])
    out: List[Dict] = []
    for d in dets:
        dup = False
        for k in out:
            if k["cls"] != d["cls"]:
                continue
            a, b = d["box"], k["box"]
            ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
            ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
            if ix2 > ix1 and iy2 > iy1:
                inter = (ix2 - ix1) * (iy2 - iy1)
                if inter / min((a[2] - a[0]) * (a[3] - a[1]),
                               (b[2] - b[0]) * (b[3] - b[1])) > 0.5:
                    dup = True
                    break
        if not dup:
            out.append(d)

    # 4) 优先 text_bubble：气泡框内含 text_bubble 则丢弃 bubble
    tb = [d for d in out if d["cls"] == 1]
    kept: List[Dict] = []
    for d in out:
        if d["cls"] == 0:
            x1, y1, x2, y2 = d["box"]
            if any(t["box"][0] >= x1 - 5 and t["box"][1] >= y1 - 5 and
                   t["box"][2] <= x2 + 5 and t["box"][3] <= y2 + 5 for t in tb):
                continue
        kept.append(d)

    # 5) 低置信 text_free 若与已保留框重叠/被包含则丢弃（碎片框）
    hi = [d for d in kept if not d.get("low")]
    final: List[Dict] = []
    for d in kept:
        if d.get("low"):
            a = d["box"]
            area = max(1, (a[2] - a[0]) * (a[3] - a[1]))
            drop = False
            for k in hi:
                b = k["box"]
                ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
                ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
                inter = max(0, ix2 - ix1) * max(0, iy2 - iy1)
                if inter / area > 0.3:
                    drop = True
                    break
            if drop:
                continue
        final.append(d)
    final.sort(key=lambda d: (d["box"][1], d["box"][0]))
    return final


def line_boxes(so, crop) -> List[List[int]]:
    """manga_det DBNet 行检测，返回 crop 坐标系下行框（按 y 排序）。"""
    h, w = crop.shape[:2]
    nh = max(32, int(round(h / 32) * 32))
    nw = max(32, int(round(w / 32) * 32))
    r = cv2.resize(crop, (nw, nh))
    o = so.run(None, {"x": _prep(r)})[0][0, 0]
    bw = (o > 0.3).astype(np.uint8) * 255
    cnts, _ = cv2.findContours(bw, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    boxes = []
    for c in cnts:
        x0, y0, ww, hh = cv2.boundingRect(c)
        if ww * hh < 15:
            continue
        boxes.append([int(x0 / (nw / w)), int(y0 / (nh / h)),
                      int((x0 + ww) / (nw / w)), int((y0 + hh) / (nh / h))])
    boxes.sort(key=lambda b: b[1])
    return boxes


# --------------------------------------------------------------------------
# 纯函数：韩文门控 / 拟声词词典 / 译文过滤（原 stage4）
# --------------------------------------------------------------------------
SFX = {"와르르": "哗啦啦", "와르륵": "哗啦", "찰랑": "哗啦", "찰랑찰랑": "哗啦啦",
       "줄줄": "哗啦啦", "줄줄줄": "哗啦啦", "주룩주룩": "哗啦啦", "보글보글": "咕嘟咕嘟",
       "꿀꺽": "咕咚", "꿀꺽꿀꺽": "咕咚咕咚", "드르륵": "隆隆", "드르르": "隆隆",
       "드륵": "咔哒", "드르": "隆隆", "쿵": "咚", "쿵쿵": "咚咚", "두근두근": "扑通扑通",
       "삐걱": "吱呀", "탁": "啪", "짝": "啪", "철퍽": "啪嗒", "휙": "呼",
       "웅성웅성": "嗡嗡", "경악": "惊愕", "헉": "呃", "슥": "嗖"}

_BAD_TRANSLATION = ["Glossary", "保持", "ONLY", "翻译的忠实", "You are", "术语解释",
                    "只输出", "不要解释", "要翻译", "翻译的", "Translate",
                    "简体中文", "翻译成", "翻译为", "韩语", "韩文", "请翻译",
                    "谷歌翻译", "Google", "百度翻译", "机器翻译"]


def valid_korean(text: str) -> bool:
    """韩文有效性门控：过滤英文标签、数字噪声、拟声词误检残留。"""
    hangul = [c for c in text if "\uac00" <= c <= "\ud7a3"]
    other = [c for c in text if c.isalnum() and not ("\uac00" <= c <= "\ud7a3")]
    if len(hangul) < 2:
        return False
    if len(hangul) / max(1, len(hangul) + len(other)) < 0.7:
        return False
    return True


def lookup_sfx(ko: str) -> Optional[str]:
    """拟声词词典查询（含单字容错：채랑↔찰랑）。只对 text_free 用。"""
    key = re.sub(r"[^\uac00-\ud7a3]", "", ko)
    if key in SFX:
        return SFX[key]
    if 2 <= len(key) <= 4:
        for k2, v2 in SFX.items():
            if len(k2) == len(key) and sum(a != b for a, b in zip(k2, key)) == 1:
                return v2
    return None


def clean_translation(r: str, ko: str = "", cls: Optional[str] = None) -> Optional[str]:
    """译文过滤：去前缀、滤指令污染、术语表复述、重复与异常长度。"""
    if not r:
        return None
    r = re.sub(r"^(翻译|译文|翻译结果|Translation)\s*[:：]\s*", "", r).strip()
    r = re.sub(r"^只输出[^：:。]{0,10}[：:]?", "", r).strip()
    if any(k in r for k in _BAD_TRANSLATION):
        return None
    if "=" in r:                                # 术语表复述（경야=京雅…）
        return None
    if re.search(r"(.)\1{6,}", r):              # 单字重复
        return None
    if re.search(r"(.{2,4})\1{4,}", r):          # 短语重复（你说你说…）
        return None
    flat = re.sub(r"[，。！？、,.!?·…：:；;\s]", "", r)
    if re.search(r"(.{2,4}?)\1{2,}", flat):     # 忽略标点的三次重复
        return None
    if len(r) > 200:
        return None
    if ko and cls != "text_free" and len("".join(ko.split())) < 5 and len(r) <= 6:
        return None
    if not re.search(r"[0-9A-Za-z\u4e00-\u9fff\uac00-\ud7a3]", r):
        return None
    return r or None


# --------------------------------------------------------------------------
# 纯函数：擦除 mask / LaMa / 平滑（原 stage5）
# --------------------------------------------------------------------------
def _ink_mask(big, box, pad: int = 10, k: int = 21):
    """只取文字笔画+白色描边的墨迹 mask（膨胀 k），保留气泡边框/背景渐变。"""
    H, W = big.shape[:2]
    x1, y1, x2, y2 = [v * 2 for v in box]
    mx1, my1 = max(0, x1 - pad), max(0, y1 - pad)
    mx2, my2 = min(W, x2 + pad), min(H, y2 + pad)
    reg = big[my1:my2, mx1:mx2]
    if reg.size == 0:
        return np.zeros((H, W), np.uint8)
    g = cv2.cvtColor(reg, cv2.COLOR_BGR2GRAY)
    bg = cv2.medianBlur(g, 31)
    ink = (np.abs(bg.astype(np.int16) - g.astype(np.int16)) > 35).astype(np.uint8) * 255
    ink = cv2.dilate(ink, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)), iterations=1)
    m = np.zeros((H, W), np.uint8)
    m[my1:my2, mx1:mx2] = ink
    return m


def _stroke_mask(img, box, pad: int = 8):
    """笔画级 mask（2x uint8）：只覆盖字形笔画并小幅外扩。

    用于「长句压在复杂插画上」：SAM 会给出整块实心 mask，整块重绘会把底下的
    头发/纹理抹平；改为只擦笔画，让 LaMa 只补细缝。
    """
    H, W = img.shape[:2]
    x1, y1 = max(0, box[0] - pad), max(0, box[1] - pad)
    x2, y2 = min(W, box[2] + pad), min(H, box[3] + pad)
    crop = img[y1:y2, x1:x2]
    if crop.size == 0:
        return np.zeros((H * 2, W * 2), np.uint8)
    g = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    bg = cv2.medianBlur(g, 21)
    ink = (np.abs(bg.astype(np.int16) - g.astype(np.int16)) > 35).astype(np.uint8) * 255
    ink = cv2.dilate(ink, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)))
    m1 = np.zeros((H, W), np.uint8)
    m1[y1:y2, x1:x2] = ink
    m2 = cv2.resize(m1, (W * 2, H * 2), interpolation=cv2.INTER_NEAREST)
    return cv2.dilate(m2, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)))


def _palette(lab, m, k: int = 3):
    px = lab[m]
    if len(px) < 10:
        return None
    if len(px) > 3000:
        px = px[np.random.RandomState(0).choice(len(px), 3000, replace=False)]
    _, _, ctr = cv2.kmeans(px.astype(np.float32), k, None,
                           (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 15, 1.0),
                           2, cv2.KMEANS_PP_CENTERS)
    return ctr


def _text_free_mask(img, det_box, ncell, ocr_rect, mso, pred):
    """艺术字/拟声词的字形级 mask（1x 全图 bool）。只覆盖字形像素，不整块擦插画。

    1) manga_det 在扩大搜索窗内给「词框」（比 RT-DETR 的碎片框完整）
    2) SAM box prompt：词框 / 词框外扩 25% / 按音节数分格 → 收集候选
    3) 校验：score≥0.75、面积占比、墨迹占比≥0.85、颜色与主字形一致（Δ≤30）
    4) 颜色约束邻域补全（Δ≤22 补断笔）+ 白色描边生长，限制在词框外扩 15% 内
    失败返回 None（调用方回退到笔画级/墨迹 mask）。
    """
    H, W = img.shape[:2]
    x1, y1, x2, y2 = det_box
    w, h = x2 - x1, y2 - y1
    pad = int(max(w, h) * 0.55)
    sx1, sy1 = max(0, x1 - pad), max(0, y1 - pad)
    sx2, sy2 = min(W, x2 + pad), min(H, y2 + pad)
    if ocr_rect:
        sx1 = min(sx1, ocr_rect[0])
        sy1 = min(sy1, ocr_rect[1])
        sx2 = max(sx2, ocr_rect[2])
        sy2 = max(sy2, ocr_rect[3])
    crop = img[sy1:sy2, sx1:sx2]
    ch, cw = crop.shape[:2]
    if ch < 16 or cw < 16:
        return None
    c2 = cv2.resize(crop, (cw * 2, ch * 2), interpolation=cv2.INTER_CUBIC)
    bs = [b for b in line_boxes(mso, c2) if (b[2] - b[0]) * (b[3] - b[1]) > 200]
    if bs:
        wx1 = min(b[0] for b in bs) // 2
        wy1 = min(b[1] for b in bs) // 2
        wx2 = max(b[2] for b in bs) // 2
        wy2 = max(b[3] for b in bs) // 2
    else:                                  # 没检出词框 → 用检测框
        wx1, wy1, wx2, wy2 = x1 - sx1, y1 - sy1, x2 - sx1, y2 - sy1
    ww, hh = wx2 - wx1, wy2 - wy1
    if ww < 8 or hh < 8:
        return None
    g = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    bg = cv2.medianBlur(g, 31)
    ink = (np.abs(bg.astype(np.int16) - g.astype(np.int16)) > 30).astype(np.uint8)
    ink_d = cv2.dilate(ink, np.ones((5, 5), np.uint8)) > 0
    lab = cv2.cvtColor(crop, cv2.COLOR_BGR2LAB).astype(np.int16)
    pred.set_image(cv2.cvtColor(crop, cv2.COLOR_BGR2RGB))

    boxes = [(wx1, wy1, wx2, wy2),
             (max(0, wx1 - 0.25 * ww), max(0, wy1 - 0.25 * hh),
              min(cw, wx2 + 0.25 * ww), min(ch, wy2 + 0.25 * hh))]
    for i in range(ncell):                 # 按音节数分格，抓倾斜/分离的字形
        if hh >= ww:
            boxes.append((wx1, wy1 + int(hh * i / ncell), wx2, wy1 + int(hh * (i + 1) / ncell)))
        else:
            boxes.append((wx1 + int(ww * i / ncell), wy1, wx1 + int(ww * (i + 1) / ncell), wy2))
    cands = []
    for b in boxes:
        b = [max(0, b[0]), max(0, b[1]), min(cw, b[2]), min(ch, b[3])]
        if b[2] - b[0] < 8 or b[3] - b[1] < 8:
            continue
        masks, scores, _ = pred.predict(box=np.array(b, np.float32)[None, :],
                                        multimask_output=True)
        for i in range(3):
            m = masks[i]
            a = int(m.sum())
            if scores[i] < 0.75 or a < 250 or a > 0.25 * ch * cw:
                continue
            if float((m & ink_d).sum() / a) < 0.85:
                continue
            cands.append((float(scores[i]), a, m))
    if not cands:
        return None
    cands.sort(key=lambda t: -t[1])        # 最大候选作种子（整词）
    union = cands[0][2].copy()
    sp = _palette(lab, cands[0][2])
    sa = cands[0][1]
    for sc, a, m in cands[1:]:
        if a > 1.5 * sa or sc < 0.75:
            continue
        pm = _palette(lab, m)
        if pm is None or sp is None:
            continue
        if float(np.abs(pm[:, None, :] - sp[None, :, :]).sum(-1).min()) > 30:
            continue
        union |= m
    # 颜色约束邻域补全：只并入与字形同色且相邻的墨迹，补断笔
    mask = union.copy()
    for _ in range(8):
        grow = cv2.dilate(mask.astype(np.uint8), np.ones((5, 5), np.uint8)) > 0
        cand = grow & ink_d & ~mask
        if not cand.any():
            break
        idx = np.argwhere(cand)
        d = np.abs(lab[idx[:, 0], idx[:, 1]][:, None, :] - sp[None, :, :]).sum(-1).min(axis=1)
        sel = idx[d <= 22]
        if len(sel) == 0:
            break
        mask[sel[:, 0], sel[:, 1]] = True
    # 白色描边生长（限制 6 轮，约 12px）
    spread = crop.max(axis=2).astype(np.int16) - crop.min(axis=2).astype(np.int16)
    whiteish = (g > 225) & (spread < 25)
    for _ in range(6):
        grow = cv2.dilate(mask.astype(np.uint8), np.ones((5, 5), np.uint8)) > 0
        add = grow & whiteish & ~mask
        if add.sum() == 0:
            break
        mask |= add
    # 空间约束：所有生长不得超出「词框 ∪ 检测框」外扩 15%
    mg = int(0.15 * max(ww, hh))
    dx1, dy1, dx2, dy2 = x1 - sx1, y1 - sy1, x2 - sx1, y2 - sy1
    bx1, by1 = max(0, min(wx1, dx1) - mg), max(0, min(wy1, dy1) - mg)
    bx2, by2 = min(cw, max(wx2, dx2) + mg), min(ch, max(wy2, dy2) + mg)
    bound = np.zeros_like(mask)
    bound[by1:by2, bx1:bx2] = True
    mask &= bound
    out = np.zeros((H, W), bool)
    out[sy1:sy2, sx1:sx2] = mask
    return out


def _lama_cc(base, mask, sess):
    """LaMa 擦除 + 用未遮挡环带做颜色校正（补偿模型系统性偏暗 ~0.8x）。"""
    H, W = base.shape[:2]
    result = base.copy()
    ring_k = np.ones((41, 41), np.uint8)
    tiles = [(tx, ty) for ty in range(0, H, 512) for tx in range(0, W, 512)
             if mask[ty:ty + 512, tx:tx + 512].any()]
    for tx, ty in tiles:
        crop = base[ty:ty + 512, tx:tx + 512]
        m = mask[ty:ty + 512, tx:tx + 512]
        ch, cw = crop.shape[:2]
        pc = cv2.copyMakeBorder(crop, 0, 512 - ch, 0, 512 - cw, cv2.BORDER_REFLECT)
        pm = cv2.copyMakeBorder(m, 0, 512 - ch, 0, 512 - cw, cv2.BORDER_CONSTANT, value=0)
        rgb = cv2.cvtColor(pc, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
        o = sess.run(None, {"image": rgb.transpose(2, 0, 1)[None, ...],
                            "mask": (pm > 0).astype(np.float32)[None, None, ...]})[0][0]
        res = np.clip(o.transpose(1, 2, 0), 0, 255).astype(np.uint8)
        res = cv2.cvtColor(res, cv2.COLOR_RGB2BGR).astype(np.float32)
        hole = (pm > 0).astype(np.uint8)
        ring = (cv2.dilate(hole, ring_k) > 0) & (hole == 0)
        if ring.sum() > 200:
            for c in range(3):
                a = float(pc[..., c][ring].mean())
                b = float(res[..., c][ring].mean())
                if b > 1:
                    res[..., c] = np.clip(res[..., c] * (a / b), 0, 255)
        result[ty:ty + ch, tx:tx + cw] = np.where(pm[..., None] > 0,
                                                  res.astype(np.uint8), pc)[:ch, :cw]
    return result


def _smooth_fill(orig, filled, mask, sigma: float = 7):
    """填充区内部轻度平滑 + 边界羽化，减轻斑驳感（不改动 mask 外像素）。"""
    m = (mask > 0).astype(np.float32)
    blurred = cv2.GaussianBlur(filled, (0, 0), sigma)
    dist = cv2.distanceTransform((m > 0).astype(np.uint8), cv2.DIST_L2, 5)
    w = np.clip(dist / max(1.0, dist.max() * 0.5), 0, 1)[..., None]
    blend = filled.astype(np.float32) * (1 - w) + blurred.astype(np.float32) * w
    feather = cv2.GaussianBlur(m, (0, 0), 2)[..., None]
    out = orig.astype(np.float32) * (1 - feather) + blend * feather
    return np.clip(out, 0, 255).astype(np.uint8)


def _iou_keep(a, b) -> float:
    x1 = max(a[0], b[0])
    y1 = max(a[1], b[1])
    x2 = min(a[2], b[2])
    y2 = min(a[3], b[3])
    if x2 <= x1 or y2 <= y1:
        return 0.0
    inter = (x2 - x1) * (y2 - y1)
    return inter / min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1]))


_FONT_CANDIDATES = [
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "C:/Windows/Fonts/msyh.ttc",
]


def find_font(explicit: str = "") -> str:
    """中文字体路径：显式 > 常见系统路径。找不到返回空串（调用方报人话）。"""
    if explicit and Path(explicit).is_file():
        return explicit
    for p in _FONT_CANDIDATES:
        if Path(p).is_file():
            return p
    return ""


def imread_any(path) -> "np.ndarray":
    """读图（支持中文/特殊字符路径：先读字节再 imdecode）。"""
    if cv2 is None or np is None:
        raise V3Error(f"v3.2 引擎缺依赖：{_IMPORT_ERR}（pip install -r deploy/requirements-v3.txt）")
    data = Path(path).read_bytes()
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise V3Error(f"读不出图片：{path}")
    return img


# --------------------------------------------------------------------------
# 引擎
# --------------------------------------------------------------------------
@dataclass
class V3Options:
    model_dir: str = ""
    use_sam: bool = True
    use_lama: bool = True
    use_ft: bool = True
    tile: int = 640
    stride: int = 512
    thr_free: float = 0.08
    thr_bub: float = 0.5
    min_font: int = 16
    max_font: int = 64
    font_path: str = ""
    translate_sfx: bool = True
    glossary: str = ""
    out_2x: bool = False            # 成品保留 2x（默认缩回原图尺寸，与站点其它引擎一致）


class V3Engine:
    """v3.2 整页流水线引擎：一页进 → 识别条目 / 擦除排版后的成品图。

    线程安全约定：ONNX 会话本身可并发 `run()`；SAM predictor 的 `set_image`
    和 Manga-ft VLM 的 `generate` 有内部状态，分别用锁串行；LaMa 会话可并发，
    但 stage5 在页面内是顺序执行的，所以渲染路径整体加一把锁更简单可靠。
    """

    def __init__(self, opt: Optional[V3Options] = None,
                 log: Optional[Callable[[str], None]] = None) -> None:
        self.opt = opt or V3Options()
        self.dir = resolve_model_dir(self.opt.model_dir)
        self.log = log or (lambda m: None)
        self._sess: Dict[str, object] = {}
        self._qota_chars: Optional[List[str]] = None
        self._ft_read: Optional[Callable] = None
        self._ft_failed = False
        self._sam: Optional[object] = None
        self._sam_failed = False
        self._lama_failed = False
        self._lock = threading.RLock()       # 模型加载 / 渲染串行
        self._sam_lock = threading.RLock()
        self._ft_lock = threading.RLock()

    # -- 状态 ------------------------------------------------------------
    def model_ready(self, mid: str) -> bool:
        return bool(model_state(mid, str(self.dir))["ready"])

    def status(self) -> Dict:
        """模型齐不齐、缺哪些、哪些可选特性可用。不发请求，只看文件。"""
        missing: List[str] = []
        missing_opt: List[str] = []
        for mid, spec in MODEL_SPECS.items():
            if not self.model_ready(mid):
                (missing if spec["required"] else missing_opt).append(mid)
        deps_ok = _IMPORT_ERR is None
        ok = deps_ok and not missing
        if not deps_ok:
            detail = f"缺 Python 依赖：{_IMPORT_ERR}"
        elif missing:
            detail = ("缺必需模型：" + "、".join(missing) +
                      f"（目录 {self.dir}；运行 python3 src/manga_v3.py download core 下载）")
        else:
            feats = [n for n, on in (("SAM", self.opt.use_sam and "sam" not in missing_opt),
                                     ("LaMa", self.opt.use_lama and "lama" not in missing_opt),
                                     ("Manga-ft", self.opt.use_ft and "ft" not in missing_opt))
                     if on]
            detail = "核心模型就绪" + (" · 增强：" + "/".join(feats) if feats else " · 仅基础擦除")
        return {"ok": ok, "missing": missing, "missing_optional": missing_opt,
                "detail": detail, "model_dir": str(self.dir),
                "features": {
                    "det": "det" not in missing,
                    "md": "md" not in missing,
                    "qota": "qota" not in missing,
                    "ft": self.opt.use_ft and "ft" not in missing_opt,
                    "sam": self.opt.use_sam and "sam" not in missing_opt,
                    "lama": self.opt.use_lama and "lama" not in missing_opt,
                    "tri": "tri" not in missing_opt,
                }}

    def check(self) -> str:
        """必需模型/依赖缺失时抛人话错误，就绪时返回一句摘要。"""
        st = self.status()
        if not st["ok"]:
            raise V3Error(st["detail"])
        feats = []
        if st["features"]["ft"]:
            feats.append("Manga-ft")
        if st["features"]["sam"]:
            feats.append("SAM")
        if st["features"]["lama"]:
            feats.append("LaMa")
        return ("检测 RT-DETR + 行分割 DBNet + Qota 就绪"
                + (" · " + "/".join(feats) if feats else " · 无增强模型（基础擦除）"))

    # -- 模型加载 --------------------------------------------------------
    def _session(self, rel: str):
        with self._lock:
            s = self._sess.get(rel)
            if s is not None:
                return s
            p = self.dir / rel
            if not p.is_file():
                raise V3Error(f"缺模型文件：{p}（运行 python3 src/manga_v3.py download 补下）")
            try:
                import onnxruntime as ort
            except ImportError as e:  # pragma: no cover
                raise V3Error("缺 onnxruntime（pip install onnxruntime）") from e
            s = ort.InferenceSession(str(p), providers=["CPUExecutionProvider"])
            self._sess[rel] = s
            return s

    def _qota_rec(self, crop) -> str:
        chars = self._qota_chars
        if chars is None:
            cfg = self.dir / QOTA_CFG_REL
            try:
                chars = json.loads(cfg.read_text(encoding="utf-8"))["character_list"]
            except Exception as e:  # noqa: BLE001
                raise V3Error(f"读不了 Qota 字符表：{cfg}（{e}）") from e
            self._qota_chars = chars
        so = self._session(QOTA_ONNX_REL)
        h, w = crop.shape[:2]
        nw = max(32, min(int(w * 48.0 / h), 3200))
        r = cv2.resize(crop, (nw, 48), interpolation=cv2.INTER_CUBIC)
        x = (r.transpose(2, 0, 1).astype(np.float32) / 255.0 - 0.5) / 0.5
        o = so.run(None, {"x": x[None, ...]})[0][0]
        prev = -1
        ids = []
        for t in range(o.shape[0]):
            i = int(np.argmax(o[t]))
            if i != prev and i != 0:
                ids.append(i)
            prev = i
        return "".join(chars[i] for i in ids if i < len(chars))

    def _ft_read_fn(self) -> Optional[Callable]:
        """Manga-ft v1.1（PaddleOCR-VL 微调 VLM）：艺术字/拟声词识别，懒加载。"""
        if self._ft_read is not None:
            return self._ft_read
        if self._ft_failed or not self.opt.use_ft or not self.model_ready("ft"):
            return None
        with self._lock:
            if self._ft_read is not None:
                return self._ft_read
            try:
                # 关掉 transformers 的进度条与告警：from_pretrained 会往 stdout 打
                # 600 多行「Loading weights」，站点日志里会刷屏（一次就上百 KB）
                os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
                os.environ.setdefault("TRANSFORMERS_VERBOSITY", "error")
                import torch
                from PIL import Image
                from transformers import AutoModelForImageTextToText, AutoProcessor
                try:
                    from transformers.utils import logging as hf_log
                    hf_log.set_verbosity_error()
                    hf_log.disable_progress_bar()
                except Exception:  # noqa: BLE001
                    pass
                d = str(self.dir / FT_REL)
                # 该微调仓库只放了权重/配置，没带自定义 .py；config.auto_map 指向
                # 的 configuration_paddleocr_vl.py 实际在 transformers 5.x 原生实现。
                # 不能传 trust_remote_code=True，否则会去找不存在的本地 .py 报错。
                _check_manga_ft_runtime()
                model = _from_pretrained_compat(
                    AutoModelForImageTextToText, d, dtype=torch.bfloat16,
                    attn_implementation="sdpa").eval()
                proc = AutoProcessor.from_pretrained(d)
                size = {"shortest_edge": proc.image_processor.size["shortest_edge"],
                        "longest_edge": 1280 * 28 * 28}

                def _read(im):
                    pil = Image.fromarray(cv2.cvtColor(im, cv2.COLOR_BGR2RGB))
                    msgs = [{"role": "user", "content": [{"type": "image"},
                                                         {"type": "text", "text": FT_PROMPT}]}]
                    pr = proc.apply_chat_template(msgs, add_generation_prompt=True,
                                                  tokenize=False)
                    inp = proc(text=[pr], images=[pil], padding=True, padding_side="left",
                               return_tensors="pt", images_kwargs={"size": size})
                    with torch.inference_mode():
                        g = model.generate(**inp, max_new_tokens=64, do_sample=False,
                                           use_cache=True)
                    return proc.tokenizer.decode(
                        g[0][inp["input_ids"].shape[-1]:],
                        skip_special_tokens=True).strip()

                self.log(f"v3 OCR：Manga-ft v1.1 已加载（{d}）")
                self._ft_read = _read
                return _read
            except Exception as e:  # noqa: BLE001
                self._ft_failed = True
                self.log(f"v3 OCR：Manga-ft 加载失败（{type(e).__name__}: {e}），"
                         f"text_free 改用 Qota")
                return None

    def _sam_predictor(self):
        if self._sam is not None:
            return self._sam
        if self._sam_failed or not self.opt.use_sam or not self.model_ready("sam"):
            return None
        with self._lock:
            if self._sam is not None:
                return self._sam
            try:
                from segment_anything import SamPredictor, sam_model_registry
                sam = sam_model_registry["vit_b"](checkpoint=str(self.dir / SAM_REL))
                sam.eval()
                self._sam = SamPredictor(sam)
                self.log("v3 擦除：SAM ViT-B 已加载")
                return self._sam
            except Exception as e:  # noqa: BLE001
                self._sam_failed = True
                self.log(f"v3 擦除：SAM 不可用（{type(e).__name__}: {e}），"
                         f"text_free 回退笔画/墨迹 mask")
                return None

    def _lama_session(self):
        if self._lama_failed or not self.opt.use_lama or not self.model_ready("lama"):
            return None
        try:
            return self._session(LAMA_REL)
        except Exception as e:  # noqa: BLE001
            self._lama_failed = True
            self.log(f"v3 擦除：LaMa 不可用（{type(e).__name__}: {e}），回退 TELEA")
            return None

    # -- 识别（阶段 1 → 0 → 2 → 3）--------------------------------------
    def read_page(self, path) -> List[Dict]:
        return self.read_image(imread_any(path))

    def read_image(self, img) -> List[Dict]:
        """一页图 → 识别条目 [{box, cls, score, low, ko, src, rect, rect3_used}]。"""
        if img is None or getattr(img, "size", 0) == 0:
            return []
        self.check()
        H, W = img.shape[:2]
        dets = detect_tiled(self._session(DET_REL), img, tile=self.opt.tile,
                            stride=self.opt.stride, thr_free=self.opt.thr_free,
                            thr_bub=self.opt.thr_bub)
        md = self._session(MD_REL)
        hi_boxes = [d["box"] for d in dets if not d.get("low")]
        items: List[Dict] = []

        def hangul_n(s: str) -> int:
            return sum("\uac00" <= c <= "\ud7a3" for c in s)

        for d in dets:
            x1, y1, x2, y2 = d["box"]
            if d["cls_name"] == "text_free":
                # 艺术字/拟声词：不切行（会切掉字形），整框按长边 35% 外扩
                pad = max(int(max(x2 - x1, y2 - y1) * FT_PAD), 40)

                def fc(pd, _x1=x1, _y1=y1, _x2=x2, _y2=y2):
                    return img[max(0, _y1 - pd):min(H, _y2 + pd),
                               max(0, _x1 - pd):min(W, _x2 + pd)]

                c1 = fc(pad)
                if c1.size == 0:
                    continue
                rect1 = [max(0, x1 - pad), max(0, y1 - pad),
                         min(W, x2 + pad), min(H, y2 + pad)]
                c3, rect3 = None, None
                if d.get("low"):              # 低置信候选常是大型艺术字的碎片，多读 3x
                    c3 = fc(pad * 3)
                    rect3 = [max(0, x1 - pad * 3), max(0, y1 - pad * 3),
                             min(W, x2 + pad * 3), min(H, y2 + pad * 3)]
                    # 3x 外扩框若压到已接受的高置信框（会把别人台词读进来）→ 丢弃
                    ra = max(1, (rect3[2] - rect3[0]) * (rect3[3] - rect3[1]))
                    clash = False
                    for b in hi_boxes:
                        ix1, iy1 = max(rect3[0], b[0]), max(rect3[1], b[1])
                        ix2, iy2 = min(rect3[2], b[2]), min(rect3[3], b[3])
                        if ix2 > ix1 and iy2 > iy1:
                            inter = (ix2 - ix1) * (iy2 - iy1)
                            ba = max(1, (b[2] - b[0]) * (b[3] - b[1]))
                            if inter / ra > 0.15 or inter / ba > 0.15:
                                clash = True
                                break
                    if clash:
                        continue
                ft = self._ft_read_fn()
                src = "qota"
                use_rect, rect3_used = rect1, False
                if ft is not None:
                    with self._ft_lock:
                        txt = re.sub(r"\s+", " ", ft(c1).replace("\n", " ")).strip()
                    if d.get("low") and c3 is not None:   # 碎片框再读一次 3x，取音节多者
                        with self._ft_lock:
                            t2 = re.sub(r"\s+", " ", ft(c3).replace("\n", " ")).strip()
                        if hangul_n(t2) > hangul_n(txt):
                            txt = t2
                            use_rect, rect3_used = rect3, True
                    if hangul_n(txt) < 2:
                        if d.get("low"):            # 低置信复核未通过 → 丢弃
                            continue
                        q = self._qota_rec(c1).strip()   # 高置信框回退 Qota
                        if hangul_n(q) < 2:              # 插画噪声 → 丢弃
                            continue
                        txt, src = q, "qota"
                    else:
                        src = "manga-ft"
                else:
                    txt = self._qota_rec(c1).strip()
                    # 与参考流水线一致：高置信框回退 Qota 也要求至少 2 个韩文音节，
                    # 否则是插画噪声/英文标签，保留会变成误翻的假文本
                    if hangul_n(txt) < 2:
                        continue
                if txt:
                    items.append({"box": list(d["box"]), "cls": d["cls_name"],
                                  "score": d["score"], "low": d.get("low", False),
                                  "rect": use_rect, "rect3_used": rect3_used,
                                  "ko": txt, "src": src})
                continue

            # 气泡内：2x cubic 裁图 → DBNet 行框 → 横排中线切分 / 竖排旋转
            px1, py1 = max(0, x1 - 4), max(0, y1 - 4)
            px2, py2 = min(W, x2 + 4), min(H, y2 + 4)
            crop = img[py1:py2, px1:px2]
            if crop.size == 0:
                continue
            c2 = cv2.resize(crop, (crop.shape[1] * 2, crop.shape[0] * 2),
                            interpolation=cv2.INTER_CUBIC)
            lbs = [b for b in line_boxes(md, c2)
                   if (b[2] - b[0]) >= 10 and (b[3] - b[1]) >= 10]
            if not lbs:
                lbs = [[0, 0, c2.shape[1], c2.shape[0]]]
            H2, W2 = c2.shape[:2]
            horiz = sorted([b for b in lbs if (b[3] - b[1]) < 1.5 * (b[2] - b[0])],
                           key=lambda b: b[1])
            vert = [b for b in lbs if (b[3] - b[1]) >= 1.5 * (b[2] - b[0])]
            mids = [(horiz[i][3] + horiz[i + 1][1]) // 2 for i in range(len(horiz) - 1)]
            tops = [0] + mids
            bots = mids + [H2]
            line_crops: List[Tuple[object, bool]] = []
            for i, b in enumerate(horiz):
                hh = max(1, b[3] - b[1])
                pw = max(8, int(hh * 0.35))
                lc = c2[max(0, tops[i]):min(H2, bots[i]),
                        max(0, b[0] - pw):min(W2, b[2] + pw)]
                line_crops.append((lc, False))
            for b in vert:                     # 竖排：整框加 20% padding 后旋转 90°
                vh = max(1, b[3] - b[1])
                pw = max(8, int(vh * 0.20))
                lc = c2[max(0, b[1] - pw):min(H2, b[3] + pw),
                        max(0, b[0] - pw):min(W2, b[2] + pw)]
                line_crops.append((lc, True))
            for lc, rot in line_crops:
                if lc.size == 0:
                    continue
                if rot:
                    lc = cv2.rotate(lc, cv2.ROTATE_90_COUNTERCLOCKWISE)
                txt = self._qota_rec(lc).strip()
                if txt:
                    items.append({"box": list(d["box"]), "cls": d["cls_name"],
                                  "score": d["score"], "low": False, "rect": None,
                                  "rect3_used": False, "ko": txt, "src": "qota"})
        return items

    # -- 翻译（阶段 4：门控 + 词典 + 过滤 + 批量翻译）--------------------
    def translate_items(self, items: Sequence[Dict], translate_fn,
                        src: str = "ko", translate_sfx: Optional[bool] = None,
                        retry_fn: Optional[Callable] = None
                        ) -> Tuple[List[Dict], List[Dict]]:
        """把同一检测框的多行合并成一句，过门控后批量翻译。

        translate_fn(texts, src) -> list[str]，与站点各翻译引擎（LLM/NLLB/免费链）
        及 TriTranslator 的签名一致。返回 (译文条目, 跳过条目)。
        """
        if translate_sfx is None:
            translate_sfx = self.opt.translate_sfx
        groups: Dict[Tuple[int, ...], List[Dict]] = {}
        order: List[Tuple[int, ...]] = []
        for it in items:
            key = tuple(it["box"])
            if key not in groups:
                groups[key] = []
                order.append(key)
            groups[key].append(it)

        pending: List[Dict] = []
        skipped: List[Dict] = []
        for key in order:
            its = groups[key]
            ko = " ".join(i["ko"] for i in its).strip()
            cls = its[0]["cls"]
            score = its[0]["score"]
            if cls == "text_free" and not translate_sfx:
                continue
            if not valid_korean(ko):
                skipped.append({"box": list(key), "cls": cls, "ko": ko,
                                "reason": "非韩文/低质量"})
                continue
            zh = lookup_sfx(ko) if cls == "text_free" else None
            pending.append({"box": list(key), "cls": cls, "score": score, "ko": ko,
                            "zh": zh, "need": zh is None,
                            "rect": its[0].get("rect"),
                            "rect3_used": its[0].get("rect3_used", False)})

        need = [p for p in pending if p["need"]]
        if need:
            zs = translate_fn([p["ko"] for p in need], src)
            zs = list(zs) if zs is not None else []
            for i, p in enumerate(need):
                raw = zs[i] if i < len(zs) else ""
                p["zh"] = clean_translation(str(raw or "").strip(), p["ko"], p["cls"])
        # 过滤未通过的单独重试一次：原方案用简化 prompt 重试（Tri 对长 system/术语表
        # 偶尔会复述指令）；其它后端没有简化入口就原样重发一次。
        for p in [p for p in need if not p["zh"]]:
            fn = retry_fn or translate_fn
            try:
                z = fn([p["ko"]], src)
                raw = list(z)[0] if z else ""
            except Exception:  # noqa: BLE001
                raw = ""
            p["zh"] = clean_translation(str(raw or "").strip(), p["ko"], p["cls"])

        out: List[Dict] = []
        for p in pending:
            if p["zh"]:
                out.append({"box": p["box"], "cls": p["cls"], "score": p["score"],
                            "ko": p["ko"], "zh": p["zh"], "rect": p.get("rect"),
                            "rect3_used": p.get("rect3_used", False)})
            else:
                skipped.append({"box": p["box"], "cls": p["cls"], "ko": p["ko"],
                                "reason": "译文过滤"})
        return out, skipped

    # -- 擦除（阶段 5）---------------------------------------------------
    def erase_image(self, img, items: Sequence[Dict]):
        """按条目擦除原文，返回 2x 放大图（BGR）。"""
        H, W = img.shape[:2]
        big = cv2.resize(img, (W * 2, H * 2), interpolation=cv2.INTER_CUBIC)
        result = big.copy()
        sam = self._sam_predictor()
        md = self._session(MD_REL) if sam is not None else None
        lama = self._lama_session()
        for it in items:
            if not it.get("zh"):
                continue
            box = [int(v) for v in it["box"]]
            cls = it.get("cls") or ("text_free" if it.get("kind") == "stroke" else "bubble")
            if cls == "text_free":
                n_hangul = sum(1 for ch in str(it.get("ko") or "")
                               if "\uac00" <= ch <= "\ud7a3")
                m = None
                if sam is not None:
                    try:
                        with self._sam_lock:
                            m1 = _text_free_mask(img, box, 3, it.get("rect"), md, sam)
                    except Exception as e:  # noqa: BLE001
                        m1 = None
                        self.log(f"  · v3 SAM 分割失败（{type(e).__name__}: {e}），回退笔画 mask")
                    if m1 is not None:
                        bx = box
                        box_area = max(1, (bx[2] - bx[0]) * (bx[3] - bx[1]))
                        if n_hangul >= 8 and m1.sum() / box_area > 0.6:
                            m1 = None          # 长句+实心块 → 笔画级 mask，保住底图纹理
                    if m1 is not None:
                        m = cv2.resize(m1.astype(np.uint8) * 255, (W * 2, H * 2),
                                       interpolation=cv2.INTER_NEAREST)
                        m = cv2.dilate(m, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (21, 21)))
                if m is None:
                    m = (_stroke_mask(img, box) if n_hangul >= 8
                         else _ink_mask(big, box, pad=8, k=11))
                if not m.any():
                    # 极端兜底：mask 全空时整框外扩 3px@2x 填充，避免漏擦原文
                    m = np.zeros((H * 2, W * 2), np.uint8)
                    cv2.rectangle(m, (box[0] * 2 - 3, box[1] * 2 - 3),
                                  (box[2] * 2 + 3, box[3] * 2 + 3), 255, -1)
                if lama is not None:
                    try:
                        result = _lama_cc(result, m, lama)
                    except Exception as e:  # noqa: BLE001
                        self.log(f"  · v3 LaMa 失败（{type(e).__name__}: {e}），回退 TELEA")
                        result = cv2.inpaint(result, m, 7, cv2.INPAINT_TELEA)
                else:
                    result = cv2.inpaint(result, m, 7, cv2.INPAINT_TELEA)
                result = _smooth_fill(result, result, m > 0)
            else:
                m = _ink_mask(big, box)
                if not m.any():
                    m = np.zeros((H * 2, W * 2), np.uint8)
                    cv2.rectangle(m, (box[0] * 2 - 3, box[1] * 2 - 3),
                                  (box[2] * 2 + 3, box[3] * 2 + 3), 255, -1)
                result = cv2.inpaint(result, m, 7, cv2.INPAINT_TELEA)
        return result

    # -- 排版（阶段 6）---------------------------------------------------
    def typeset_image(self, clean_bgr, items: Sequence[Dict]):
        """在擦干净的 2x 图上排中文（Noto Sans CJK，自适应字号/换行/描边）。"""
        from PIL import Image, ImageDraw, ImageFont
        font_path = find_font(self.opt.font_path)
        if not font_path:
            raise V3Error("找不到中文字体（Noto Sans CJK）。"
                          "装一下：apt-get install fonts-noto-cjk，或用 fonts_path 指定字体")
        img = Image.fromarray(cv2.cvtColor(clean_bgr, cv2.COLOR_BGR2RGB))
        draw = ImageDraw.Draw(img)
        # 小框先排，避免大框盖住小框；IoU>0.4 的重复框只留一个
        cand = sorted([it for it in items if it.get("zh")],
                      key=lambda it: (it["box"][2] - it["box"][0]) *
                      (it["box"][3] - it["box"][1]))
        kept: List[Dict] = []
        for it in cand:
            if any(_iou_keep(it["box"], k["box"]) > 0.4 for k in kept):
                continue
            kept.append(it)
        PUNCT = "。！？，、,.!?·…"
        for it in kept:
            x1, y1, x2, y2 = [v * 2 for v in it["box"]]
            bw, bh = x2 - x1, y2 - y1
            zh = str(it["zh"])
            sz = max(self.opt.min_font,
                     min(int(bw / max(6, len(zh)) / 0.55), int(bh / 3.5), self.opt.max_font))
            try:
                font = ImageFont.truetype(font_path, sz)
            except Exception as e:  # noqa: BLE001
                raise V3Error(f"字体加载失败：{font_path}（{e}）") from e
            lines: List[str] = []
            cur = ""
            for c in zh:
                if draw.textlength(cur + c, font=font) > bw - 16 and cur and c not in PUNCT:
                    lines.append(cur)
                    cur = c
                else:
                    cur += c
            if cur:
                lines.append(cur)
            lh = sz * 1.3
            sy = y1 + (bh - len(lines) * lh) // 2
            for i, line in enumerate(lines):
                tw = draw.textlength(line, font=font)
                draw.text((x1 + (bw - tw) // 2, sy + i * lh), line, font=font,
                          fill=(20, 20, 20), stroke_width=2, stroke_fill=(255, 255, 255))
        return img

    def render_page(self, path, items: Sequence[Dict], dst=None) -> Path:
        """整页擦除 + 排版，写到 dst（缺省原文件名加 _v3）。"""
        src = Path(path)
        if dst is None:
            dst = src.with_name(src.stem + "_v3" + src.suffix)
        dst = Path(dst)
        dst.parent.mkdir(parents=True, exist_ok=True)
        img = imread_any(src)
        clean = self.erase_image(img, items)
        pil = self.typeset_image(clean, items)
        # 擦除/排版都在 2x 图上做（精度），默认缩回原图尺寸再落盘：
        # 与站点其它引擎输出同尺寸，阅读器切换原文/译文不跳变，长条页也不会
        # 触发 WebP 的 16383 像素边长上限（2x 后 9600px 页会变成 19200px）。
        if not self.opt.out_2x and pil.size != (img.shape[1], img.shape[0]):
            from PIL import Image
            pil = pil.resize((img.shape[1], img.shape[0]), Image.LANCZOS)
        if dst.suffix.lower() in (".jpg", ".jpeg"):
            pil.save(dst, quality=95, subsampling=0)
        elif dst.suffix.lower() == ".webp":
            pil.save(dst, quality=92, method=4)
        else:
            pil.save(dst)
        return dst


# --------------------------------------------------------------------------
# 可选：Tri-1.8B 本机翻译（v3.2 原方案；站点一般用 LLM/NLLB，不需要）
# --------------------------------------------------------------------------
class TriTranslator:
    """Tri-1.8B（bf16 纯 CPU）韩→中。只有 v3_translate=tri 才会加载（约 7 GB）。"""

    SYS = ("You are a translator. Translate Korean into natural Simplified Chinese. "
           "Output ONLY the translation, no explanation.")
    GLOSS = "Glossary (keep consistent): 경야=京雅, 그 자=那个人. Casual drunken-chat tone."

    def __init__(self, model_dir: str = "", glossary: str = "",
                 log: Optional[Callable[[str], None]] = None) -> None:
        self.dir = Path(model_dir) if model_dir else (resolve_model_dir() / TRI_REL)
        # 新方案要求固定术语表行始终前置（稳定称呼/语气）；用户自定义术语只能追加
        extra = (glossary or "").strip()
        if not extra:
            self.glossary = self.GLOSS
        elif self.GLOSS in extra:
            self.glossary = extra
        else:
            self.glossary = self.GLOSS + " " + extra
        self.log = log or (lambda m: None)
        self._tok = None
        self._model = None
        self._lock = threading.RLock()
        self._gen_lock = threading.RLock()   # 页面并发时串行生成：CPU 推理 & 会话安全

    def _load(self) -> None:
        if self._model is not None:
            return
        with self._lock:
            if self._model is not None:
                return
            if not (self.dir / "config.json").is_file():
                raise V3Error(
                    f"Tri-1.8B 未下载（{self.dir}）。要么先跑 "
                    f"python3 src/manga_v3.py download tri，要么把 v3_translate 改成 "
                    f"llm / localmt / free / auto")
            import torch
            from transformers import AutoModelForCausalLM, AutoTokenizer
            from transformers.utils import logging as hf_logging
            hf_logging.set_verbosity_error()
            hf_logging.disable_progress_bar()
            self._tok = AutoTokenizer.from_pretrained(str(self.dir))
            # 仓库把模板单独放在 chat_template.jinja，旧版 transformers 不会自动读；
            # 分词器没带模板时手动补上，否则 apply_chat_template 直接报错
            if not getattr(self._tok, "chat_template", None):
                tpl = self.dir / "chat_template.jinja"
                if tpl.is_file():
                    self._tok.chat_template = tpl.read_text(encoding="utf-8")
            if not getattr(self._tok, "chat_template", None):
                self._tok.chat_template = (
                    "{% for m in messages %}{{'<|im_start|>' + m['role'] + '\\n' + "
                    "m['content'] + '<|im_end|>' + '\\n'}}{% endfor %}"
                    "{% if add_generation_prompt %}{{ '<|im_start|>assistant\\n' }}{% endif %}")
            self._model = _from_pretrained_compat(
                AutoModelForCausalLM, str(self.dir), dtype=torch.bfloat16,
                device_map="cpu").eval()
            self.log(f"v3 翻译：Tri-1.8B 已加载（{self.dir}）")

    def _generate(self, msgs: List[Dict]) -> str:
        import torch
        with self._gen_lock:
            inp = self._tok.apply_chat_template(
                msgs, return_tensors="pt", add_generation_prompt=True,
                return_dict=True)["input_ids"]
            with torch.no_grad():
                o = self._model.generate(inp, max_new_tokens=96, do_sample=False,
                                         pad_token_id=self._tok.eos_token_id)
            return self._tok.decode(o[0][len(inp[0]):], skip_special_tokens=True).strip()

    def translate(self, texts: Sequence[str], src: str = "ko") -> List[str]:
        """参考方案 stage4 的完整 prompt（system + 术语表 + 原文）。"""
        if not texts:
            return []
        self._load()
        out: List[str] = []
        for text in texts:
            msgs = [{"role": "system", "content": self.SYS},
                    {"role": "user",
                     "content": f"{self.glossary}\nTranslate Korean into Chinese:\n{text} <zh>"}]
            out.append(self._generate(msgs))
        return out

    def translate_simple(self, texts: Sequence[str], src: str = "ko") -> List[str]:
        """首次译文被过滤时的简化 prompt 重试（与参考方案 `tr(simple=True)` 一致）。"""
        if not texts:
            return []
        self._load()
        out: List[str] = []
        for text in texts:
            msgs = [{"role": "user",
                     "content": f"Translate Korean to Chinese. Only output the translation:\n{text} <zh>"}]
            out.append(self._generate(msgs))
        return out

    def flush(self) -> None:
        """对齐其他翻译后端接口。Tri 没有落盘缓存，无需操作。"""
        return None

    def summary(self) -> str:
        return "本机翻译：Tri-1.8B（CPU）" if self._model is not None else ""


# --------------------------------------------------------------------------
# 命令行：status / download / test
# --------------------------------------------------------------------------
def _cli_status() -> int:
    eng = V3Engine()
    st = eng.status()
    print(f"模型目录：{st['model_dir']}")
    for mid, spec in MODEL_SPECS.items():
        mst = model_state(mid, str(eng.dir))
        mark = "√" if mst["ready"] else ("-" if not spec["required"] else "×")
        tag = "必需" if spec["required"] else "可选"
        print(f"  {mark} [{tag}] {mid:<5} {spec['name']}  "
              f"({mst['bytes'] / 1e6:.1f}/{spec['size'] / 1e6:.0f} MB)")
    print(("就绪：" if st["ok"] else "未就绪：") + st["detail"])
    return 0 if st["ok"] else 1


def _cli_download(argv: Sequence[str]) -> int:
    want = list(argv) or ["core"]
    ids: List[str] = []
    for w in want:
        if w == "all":
            ids = list(MODEL_SPECS)
        elif w == "core":
            ids += CORE_MODELS
        elif w in MODEL_SPECS:
            ids.append(w)
        else:
            print(f"不认识的模型：{w}（可选：all / core / {' / '.join(MODEL_SPECS)}）")
            return 2
    last = [0.0]

    def on_bytes(done: int, total: int) -> None:
        now = time.time()
        if now - last[0] < 1.0 and done < total:
            return
        last[0] = now
        if total:
            print(f"\r  {done / 1e6:8.1f} / {total / 1e6:.1f} MB  ({done / total * 100:5.1f}%)",
                  end="", flush=True)

    ok = True
    for mid in ids:
        try:
            ok = ensure_model(mid, log=print, on_bytes=on_bytes) and ok
        except V3Error as e:
            print(f"\n× {e}")
            ok = False
    print()
    return 0 if ok else 1


def _cli_test(path: str, translate: str = "") -> int:
    eng = V3Engine(log=print)
    print(eng.check())
    t0 = time.time()
    items = eng.read_page(path)
    print(f"识别 {len(items)} 条（{time.time() - t0:.1f}s）")
    for it in items:
        print(f"  [{it['cls']}] {it['ko']}  ({it['src']})")
    t1 = time.time()
    zh = [f"（译文）{it['ko']}" for it in items]
    done = [{"box": it["box"], "cls": it["cls"], "ko": it["ko"], "zh": z}
            for it, z in zip(items, zh)]
    dst = eng.render_page(path, done, Path(path).with_name(Path(path).stem + "_v3.png"))
    print(f"擦除+排版完成（{time.time() - t1:.1f}s）：{dst}")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args[0] if args else "status"
    if cmd == "status":
        return _cli_status()
    if cmd == "download":
        return _cli_download(args[1:])
    if cmd == "test":
        if len(args) < 2:
            print("用法：python3 src/manga_v3.py test 图片.png")
            return 2
        return _cli_test(args[1])
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
