# -*- coding: utf-8 -*-
"""
OCR 文字识别服务（云端部署版）
基于 RapidOCR（PaddleOCR 的 PP-OCR 模型转 ONNX，纯 CPU 推理）
提供 Web 传图界面 + HTTP API（/ocr、/ocr/base64）
监听 PORT 环境变量，绑定 0.0.0.0，适配云端发布。
"""
import io
import os
import re
import json
import time
import uuid
import base64
import logging
import threading
import subprocess
from typing import Any

# 离线翻译用轻量分句器（避免 stanza 首次下载模型的网络依赖），须在 import argostranslate 前设置
os.environ.setdefault("ARGOS_CHUNK_TYPE", "MINISBD")

import numpy as np
import cv2
from fastapi import FastAPI, File, UploadFile, HTTPException
from fastapi.responses import JSONResponse, HTMLResponse, Response
from pydantic import BaseModel

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("ocr")

# ------------------------------------------------------------------
# 初始化 OCR 引擎
# ------------------------------------------------------------------
def build_engine():
    """多语言 OCR：中英 + 日语 + 韩语，按语种自动切换识别模型。"""
    from ocr_multilang import MultiLangOCR
    eng = MultiLangOCR()
    log.info("多语言 OCR 引擎初始化完成（中英/日/韩）")
    return eng

engine = build_engine()

app = FastAPI(title="OCR 文字识别服务", version="1.0")

# 保存每次上传的原图，便于针对真实图片调优气泡检测
UPLOAD_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)


def _save_upload(data: bytes):
    """把上传的原图落盘（供调试），只保留最近 10 张。"""
    import time
    try:
        ts = time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time()*1000)%1000}"
        path = os.path.join(UPLOAD_DIR, f"upload_{ts}.jpg")
        with open(path, "wb") as f:
            f.write(data)
        # 更新 latest.jpg 便于直接取用
        with open(os.path.join(UPLOAD_DIR, "latest.jpg"), "wb") as f:
            f.write(data)
        files = sorted(f for f in os.listdir(UPLOAD_DIR) if f.startswith("upload_"))
        for old in files[:-10]:
            os.remove(os.path.join(UPLOAD_DIR, old))
        log.info(f"原图已保存: {path}")
    except Exception as e:
        log.warning(f"保存原图失败: {e}")


def _fix_english_spaces(text: str) -> str:
    """恢复 OCR 丢失的英文词间空格 + 修复 PP-OCRv5 的重复撇号噪声。
    用 wordninja 按词频切分连续英文串；保留标点、大小写与既有空格。
    """
    import wordninja
    # PP-OCRv5 字典噪声修复：合并连续撇号、还原缩写、清理标点旁孤立引号
    text = re.sub(r"'{2,}", "'", text)
    for suf in ["M", "LL", "VE", "D", "S", "T", "RE"]:
        text = re.sub(r"\b([A-Za-z]+)'" + suf + r"\b",
                      lambda m: m.group(1) + "'" + suf.lower(), text)
    text = re.sub(r"'([,!?.])", r"\1", text)
    text = re.sub(r"([,!?.])'", r"\1", text)
    # 连字符被拆成 '-' ：EUNAE'-'SSI -> EUNAE-SSI
    text = re.sub(r"'-'", "-", text)
    # 已经是正常带空格的英文句子不处理（含空格比例高）
    letters = sum(c.isalpha() for c in text)
    if letters < 4 or not all(ord(c) < 128 for c in text):
        return text
    # 找出连续英文单词块（允许内部大小写），逐个切分
    def repl(m):
        seg = m.group(0)
        if " " in seg:
            return seg
        words = wordninja.split(seg)
        return " ".join(words) if words else seg
    out = re.sub(r"[A-Za-z]{6,}", repl, text)
    return out


# ------------------------------------------------------------------
# 离线翻译（argostranslate，en -> zh），懒加载 + 重试
# ------------------------------------------------------------------
_translator_ready = False


def _init_translator():
    global _translator_ready
    if _translator_ready:
        return True
    try:
        import argostranslate.translate as at
        installed = {(p.from_code, p.to_code) for p in __import__(
            "argostranslate.package", fromlist=["get_installed_packages"]
        ).get_installed_packages()}
        if ("en", "zh") not in installed:
            log.warning("未安装 en->zh 翻译模型，跳过翻译")
            return False
        _translator_ready = True
        return True
    except Exception as e:
        log.warning(f"翻译引擎加载失败: {e}")
        return False


def _translate(text: str) -> str:
    """把英文气泡文本翻译成中文；失败则原样返回，不影响识别。"""
    if not text or not text.strip():
        return text
    # 含中文则无需翻译
    if re.search(r"[\u4e00-\u9fff]", text):
        return text
    if not _init_translator():
        return text
    import argostranslate.translate as at
    last = None
    for attempt in range(3):
        try:
            return at.translate(text, "en", "zh").strip()
        except Exception as e:
            last = e
            log.warning(f"翻译失败(第{attempt+1}次): {e}")
    return text  # 翻译失败降级：返回原文


def _normalize_result(raw: Any):
    """兼容不同 RapidOCR 版本的返回结构，统一成 (lines, elapsed)。"""
    elapsed = 0.0
    result = raw
    if isinstance(raw, tuple):
        result = raw[0]
        if len(raw) > 1 and raw[1]:
            elapsed = raw[1]
    lines = []
    if not result:
        return lines, elapsed
    for item in result:
        try:
            box, text, score = item[0], item[1], item[2]
            lines.append({
                "box": [[round(float(p[0]), 1), round(float(p[1]), 1)] for p in box],
                "text": str(text),
                "score": round(float(score), 4),
            })
        except Exception:
            continue
    if isinstance(elapsed, (list, tuple)):
        elapsed = sum(float(x) for x in elapsed)
    try:
        elapsed = float(elapsed)
    except Exception:
        elapsed = 0.0
    return lines, elapsed


def _is_watermark_text(text: str) -> bool:
    """站点水印/页码：不该送进翻译，更不该被烧进成品图。

    判定很保守：只有「完全没有谚文/假名/汉字」且命中站点词，或整串是数字标点
    时才丢。韩文台词里偶尔出现英文单词不受影响。
    """
    s = (text or "").strip()
    if not s:
        return True
    if re.fullmatch(r"[\d\W_]+", s):
        return True
    if re.search(r"www\.|\.com\b|\.net\b|\.org\b|https?://", s, re.I):
        return True
    has_cjk = bool(re.search(r"[\u3040-\u30ff\uac00-\ud7af\u4e00-\u9fff]", s))
    if not has_cjk and re.search(
            r"manga|manhwa|webtoon|scanlat|scan|raw|team|chapter|page|"
            r"proofread|transl|upload|edit", s, re.I):
        return True
    return False


def _group_by_bubbles(lines):
    """把检测行按'气泡/段落'聚合成完整句子。
    规则：按 y 排序；相邻行若纵向间距小于行高的 1.6 倍，
    且水平方向有足够重叠（属于同一列/同一气泡），则并入同一组。
    左右分栏（如聊天双方）因水平重叠少会自动分开。
    """
    if not lines:
        return []
    items = []
    for l in lines:
        xs = [p[0] for p in l["box"]]
        ys = [p[1] for p in l["box"]]
        items.append({
            "x0": min(xs), "x1": max(xs),
            "y0": min(ys), "y1": max(ys),
            "h": max(max(ys) - min(ys), 1),
            "text": l["text"], "score": l["score"],
        })
    items.sort(key=lambda it: (it["y0"], it["x0"]))

    groups = []
    for it in items:
        merged = False
        for g in groups:
            last = g[-1]
            v_gap = it["y0"] - last["y1"]
            if v_gap < 0:
                v_gap = 0
            # 水平重叠比例（相对于较窄的一行）
            x_overlap = max(0, min(it["x1"], last["x1"]) - max(it["x0"], last["x0"]))
            narrow = max(min(it["x1"] - it["x0"], last["x1"] - last["x0"]), 1)
            x_ratio = x_overlap / narrow
            if v_gap < max(last["h"] * 1.6, 18) and x_ratio > 0.45:
                g.append(it)
                merged = True
                break
        if not merged:
            groups.append([it])

    bubbles = []
    for g in groups:
        g.sort(key=lambda it: it["y0"])
        text = "".join(it["text"] for it in g)
        bubbles.append({
            "text": text,
            "lines": [it["text"] for it in g],
            "box": [
                [round(min(it["x0"] for it in g), 1), round(min(it["y0"] for it in g), 1)],
                [round(max(it["x1"] for it in g), 1), round(max(it["y1"] for it in g), 1)],
            ],
            "score": round(sum(it["score"] for it in g) / len(g), 4),
        })
    return bubbles


def recognize(data: bytes, render_image: bool = False, lang: str = None, skip_translate: bool = False):
    """核心识别：接收图片字节，返回结构化结果。
    自动检测语种（中/英/日/韩），用对应识别模型 + 翻译模型。
    长图（高度远大于宽度）自动横向切块识别，避免整图缩放后文字过小检测不到。
    render_image=True 时额外返回汉化后的图片字节（image/jpeg）。
    skip_translate=True 时只做识别定位（高精度模式后续会用 VLM 重识别再翻译）。
    """
    arr = np.frombuffer(data, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("无法解码图片，请确认是 JPG/PNG/WEBP 格式")
    h, w = img.shape[:2]

    # --- 语种检测 + 选识别引擎 ---
    # 环境变量 OCR_LANG 给整站兜底（韩漫站可一次性设 ko），请求参数 lang 最高优先级
    hint = (lang or os.environ.get("OCR_LANG", "")).strip().lower()
    lang = engine.detect_language(data, hint=hint) if hint else engine.detect_language(data)
    rec_engine = engine.get_engine(lang)
    log.info(f"识别语种={lang}, 使用引擎={lang}")
    is_en = (lang == "en")
    is_ko = (lang == "ko")

    # 每块目标高度：约为宽度 1.3 倍，兼顾文字清晰度与上下文；重叠区避免切断行
    slice_h = int(min(max(w * 1.3, 480), 1200))
    overlap = 60
    all_lines = []
    total_elapsed = 0.0

    if h > slice_h * 1.25:
        # 长图：分段识别
        y = 0
        while y < h:
            y2 = min(y + slice_h, h)
            crop = img[y:y2]
            raw = rec_engine(crop)
            lines, elapsed = _normalize_result(raw)
            for line in lines:
                for p in line["box"]:
                    p[1] = round(p[1] + y, 1)  # 还原到整图坐标
            all_lines.extend(lines)
            total_elapsed += float(elapsed or 0)
            if y2 >= h:
                break
            y = y2 - overlap
        # 去掉重叠区重复行（文本相同且纵向位置接近）
        all_lines.sort(key=lambda l: min(p[1] for p in l["box"]))
        dedup = []
        for line in all_lines:
            cy = sum(p[1] for p in line["box"]) / len(line["box"])
            if dedup:
                ly = sum(p[1] for p in dedup[-1]["box"]) / len(dedup[-1]["box"])
                if line["text"] == dedup[-1]["text"] and abs(cy - ly) < 25:
                    continue
            dedup.append(line)
        all_lines = dedup
    else:
        raw = rec_engine(img)
        lines, elapsed = _normalize_result(raw)
        all_lines = lines
        total_elapsed = float(elapsed or 0)

    all_lines = [l for l in all_lines if not _is_watermark_text(l["text"])]
    bubbles = _group_by_bubbles(all_lines)
    for b in bubbles:
        raw = b["text"]
        b["text_raw"] = raw
        if is_en:
            # 词间空格恢复只对英文做（日韩文字不需要，反而会拆坏）
            b["text"] = _fix_english_spaces(raw)
            b["lines"] = [_fix_english_spaces(x) for x in b["lines"]]
        elif is_ko:
            # 韩文按「上一行是否以标点结束」决定要不要补空格，别把两个词连成一个
            from ocr_multilang import join_korean_lines, normalize_korean
            b["text_raw"] = join_korean_lines(b["lines"])
            b["text"] = b["text_raw"]
            b["lines"] = [normalize_korean(x) for x in b["lines"]]
    # 批量翻译（按语种路由：en→opus, ja/ko→NLLB）
    if skip_translate:
        for b in bubbles:
            b["translated"] = ""
    else:
        from translator import translate_batch
        trans = translate_batch([b["text"] for b in bubbles], src_lang=lang)
        for b, zh in zip(bubbles, trans):
            # 清理 v5 字典噪声传导到译文的孤立引号： ?' -> ?  ,' -> ,
            zh = re.sub(r"'([,!?.])", r"\1", zh)
            zh = re.sub(r"([,!?.])'", r"\1", zh)
            b["translated"] = zh
    for l in all_lines:
        l["text_raw"] = l["text"]
        if is_en:
            l["text"] = _fix_english_spaces(l["text"])
        elif is_ko:
            from ocr_multilang import normalize_korean
            l["text"] = normalize_korean(l["text"])
    full_text = "\n".join(b["text"] for b in bubbles)
    translated_text = "\n".join(b["translated"] for b in bubbles)
    result = {
        "success": True,
        "width": w,
        "height": h,
        "lang": lang,
        "count": len(all_lines),
        "bubble_count": len(bubbles),
        "text": full_text,
        "translated": translated_text,
        "bubbles": bubbles,
        "lines": all_lines,
        "elapsed": round(total_elapsed, 3),
    }
    if render_image:
        try:
            from hanify import hanify_image
            himg, stat = hanify_image(img, bubbles)
            # 转 JPEG 字节
            bio = io.BytesIO()
            himg.save(bio, format="JPEG", quality=92)
            result["image_base64"] = base64.b64encode(bio.getvalue()).decode("ascii")
            result["render_stat"] = stat
        except Exception as e:
            log.warning(f"汉化出图失败: {e}")
            result["image_error"] = str(e)
    return result


# --------------------------- API 路由 ---------------------------
_HQ_PROBE_CACHE = None


def _hq_probe() -> tuple:
    """真实探测极致精度（VLM）能否使用。

    以前 health 硬编码宣称 PaddleOCR-VL 可用，但 .vlvenv 和 models/vl_manga
    权重经常没装；用户勾了「极致精度」只会拿到一个 failed 任务。这里按文件
    实存情况返回可读描述，让 UI / 桥接层 / 用户一眼看到真实状态。
    """
    md = os.path.join(_BASE_DIR, "models", "vl_manga")
    missing = []
    if not os.path.isfile(VL_PY):
        missing.append(".vlvenv")
    if not os.path.isfile(VL_WORKER):
        missing.append("vl_worker.py")
    if not os.path.isdir(md) or not any(
            f.endswith((".safetensors", ".bin")) for f in os.listdir(md)):
        missing.append("models/vl_manga 权重")
    if missing:
        return (f"未安装（缺 {'、'.join(missing)}）——极致精度不可用，"
                f"请用标准模式或 engine=llm", False)

    # 文件齐了还要确认 venv 里的 transformers 是 4.x（5.x 与模型自定义代码不兼容）。
    # 起一次子进程查版本，结果缓存住，别每次 health 都付这个开销。
    global _HQ_PROBE_CACHE
    if _HQ_PROBE_CACHE is None:
        ver = ""
        try:
            import subprocess
            out = subprocess.run(
                [VL_PY, "-c",
                 "import transformers;print(transformers.__version__)"],
                capture_output=True, text=True, timeout=25)
            ver = out.stdout.strip().splitlines()[-1] if out.returncode == 0 else ""
        except Exception:  # noqa: BLE001
            ver = ""
        major = ver.split(".")[0] if ver else ""
        _HQ_PROBE_CACHE = (major == "4", ver)
    ok, ver = _HQ_PROBE_CACHE
    if not ok:
        return (f"VLM 环境不兼容：.vlvenv 的 transformers={ver or '未知'}，"
                f"模型需 4.57.x——请重装 .vlvenv", False)
    return ("PaddleOCR-VL-For-Manga (漫画专用 VLM, CPU bf16)", True)


@app.get("/health")
def health():
    hq_desc, hq_ok = _hq_probe()
    return {"status": "ok", "engine": "RapidOCR / PP-OCR(ONNX)",
            "rec_model": "PP-OCRv5 server (中英日统一) + v5 korean", "device": "x86-cpu",
            "ocr_langs": ["zh", "en", "ja", "ko"], "translate": "opus-mt-en-zh + NLLB-200 (离线)",
            "hq_model": hq_desc, "hq_available": hq_ok,
            "endpoints": {"fast": "/ocr?render=1", "high_quality": "/ocr/hq"}}


@app.post("/ocr")
async def ocr_upload(file: UploadFile = File(...), render: bool = False,
                     lang: str = ""):
    """上传图片文件识别。
    render=1 时额外返回汉化图 base64（image_base64），供 Web 页面一次请求拿到译文+汉化图。
    lang=ko/ja/zh/en 可强制语种；韩漫站点的自动检测容易被水印带偏，已知语种时建议指定。
    curl -F 'file=@img.jpg' 'http://<HOST>/ocr?render=1&lang=ko'
    """
    data = await file.read()
    _save_upload(data)
    try:
        return recognize(data, render_image=render, lang=(lang or None))
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/ocr/hanify")
async def ocr_hanify(file: UploadFile = File(...)):
    """上传漫画图，返回汉化后的图片（英文气泡擦除+中文回填）。
    curl -F 'file=@comic.jpg' http://<HOST>/ocr/hanify -o hanified.jpg
    """
    data = await file.read()
    _save_upload(data)
    try:
        res = recognize(data, render_image=True)
        if res.get("image_base64"):
            import base64 as _b64
            return Response(content=_b64.b64decode(res["image_base64"]),
                            media_type="image/jpeg",
                            headers={"X-Rendered": str(res.get("render_stat", {}).get("rendered", 0))})
        raise HTTPException(status_code=500, detail=res.get("image_error", "汉化失败"))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


# ------------------- 高精度模式：VLM 逐气泡精识别 -------------------
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
VL_PY = os.path.join(_BASE_DIR, ".vlvenv", "bin", "python")
VL_WORKER = os.path.join(_BASE_DIR, "vl_worker.py")
HQ_TASKS: dict = {}
_HQ_KEEP = 5


def _clean_zh(zh: str) -> str:
    zh = re.sub(r"'([,!?.])", r"\1", zh)
    zh = re.sub(r"([,!?.])'", r"\1", zh)
    return zh


def _prefer_vlm(vlm_text: str, ppc_text: str, lang: str) -> bool:
    """逐行择优：日文信 VLM；英/韩检测 VLM 是否丢空格或明显异常，异常则回退 PP-OCR。"""
    if not vlm_text:
        return False
    if not ppc_text:
        return True
    if lang == "ja":
        return True
    # 拉丁/谚文：VLM 偶发把整行粘成超长 token（丢空格），此时回退 PP-OCR（已有 wordninja 修复）
    words = re.findall(r"[A-Za-z\uac00-\ud7af]+", vlm_text)
    if not words:
        return False
    if max(len(w) for w in words) > 12:
        return False
    # 长度差异过大（VLM 漏字或幻觉）
    if len(vlm_text) > len(ppc_text) * 1.6 or len(vlm_text) < len(ppc_text) * 0.5:
        return False
    return True


def _hq_job(task_id: str, data: bytes, render: bool, lang: str = "",
            translate: bool = True):
    """先用 PP-OCR 定位气泡，再逐气泡送 VLM 精识别，最后翻译+汉化。

    translate=False 时只回 VLM 识别的原文（translated 留空），供客户端用
    更强的翻译引擎（如大模型）来翻 —— 这是「最高准确率」档的识别层。
    """
    st = HQ_TASKS[task_id]
    try:
        st["status"] = "running"
        st["stage"] = "定位气泡"
        base = recognize(data, skip_translate=True, lang=(lang or None))
        bubbles = base.get("bubbles") or []
        lang = base.get("lang", "en")
        if not bubbles:
            st.update(status="done", stage="完成", result=base)
            return

        arr = np.frombuffer(data, dtype=np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        jobdir = os.path.join("/tmp", f"vljob_{task_id}")
        os.makedirs(jobdir, exist_ok=True)
        paths, mapping = [], []
        for i, b in enumerate(bubbles):
            xs = [p[0] for p in b["box"]]
            ys = [p[1] for p in b["box"]]
            x1, x2 = max(0, int(min(xs)) - 8), min(img.shape[1], int(max(xs)) + 8)
            y1, y2 = max(0, int(min(ys)) - 8), min(img.shape[0], int(max(ys)) + 8)
            if x2 - x1 < 20 or y2 - y1 < 12:
                continue
            p = os.path.join(jobdir, f"{i}.png")
            cv2.imwrite(p, img[y1:y2, x1:x2])
            paths.append(p)
            mapping.append(i)

        st["total"] = len(paths)
        st["done"] = 0
        st["stage"] = "VLM 精识别"
        jobf = os.path.join(jobdir, "job.json")
        with open(jobf, "w", encoding="utf-8") as f:
            json.dump({"images": paths}, f, ensure_ascii=False)

        env = os.environ.copy()
        env["HF_HUB_OFFLINE"] = "1"
        env["TRANSFORMERS_OFFLINE"] = "1"
        if not os.path.isfile(VL_PY) or not os.path.isfile(VL_WORKER):
            raise RuntimeError(
                "极致精度未安装：缺 .vlvenv 或 vl_worker.py，"
                "请在服务端安装漫画 VLM 依赖；或关掉 --local-hq 用标准模式（ RapidOCR）。")
        proc = subprocess.Popen([VL_PY, VL_WORKER, jobf], stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True, bufsize=1,
                                cwd=_BASE_DIR, env=env)
        got = {}
        for line in proc.stdout:
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                m = json.loads(line)
            except Exception:
                continue
            if "i" in m:
                got[m["i"]] = (m.get("text") or "").strip()
                st["done"] = len(got)
        proc.wait()

        for j, i in enumerate(mapping):
            t = got.get(j)
            if not t:
                continue
            b = bubbles[i]
            old = (b.get("text") or "").strip()
            b["text_ppc"] = old
            if _prefer_vlm(t, old, lang):
                b["text_vl"] = t
                b["text"] = t
                b["src"] = "vl"
            else:
                b["src"] = "ppc"

        if translate:
            st["stage"] = "翻译"
            from translator import translate_batch
            tr = translate_batch([b["text"] for b in bubbles], src_lang=lang)
            for b, z in zip(bubbles, tr):
                b["translated"] = _clean_zh(z)
        else:
            st["stage"] = "识别完成（译文交给客户端）"
            for b in bubbles:
                b["translated"] = ""

        result = dict(base)
        result["bubbles"] = bubbles
        result["text"] = "\n".join(b["text"] for b in bubbles)
        result["translated"] = "\n".join(b.get("translated", "") for b in bubbles)
        result["hq"] = True

        if render and translate:
            st["stage"] = "汉化出图"
            try:
                from hanify import hanify_image
                himg, stat = hanify_image(img, bubbles)
                bio = io.BytesIO()
                himg.save(bio, format="JPEG", quality=92)
                result["image_base64"] = base64.b64encode(bio.getvalue()).decode("ascii")
                result["render_stat"] = stat
            except Exception as e:
                log.warning(f"HQ 汉化出图失败: {e}")
                result["image_error"] = str(e)

        st["result"] = result
        st.update(status="done", stage="完成")
        log.info(f"HQ 任务 {task_id} 完成：{len(paths)} 个气泡（VLM 精识别）")
    except Exception as e:
        log.exception("HQ 任务失败")
        st.update(status="error", error=f"{type(e).__name__}: {e}")


@app.post("/ocr/hq")
async def ocr_hq(file: UploadFile = File(...), render: bool = True, lang: str = "",
                 translate: bool = True):
    """高精度模式：逐气泡用漫画专用 VLM 精识别（较慢，异步任务）。
    返回 task_id，轮询 /ocr/hq/{task_id} 获取进度与结果。
    translate=0：只回识别原文，译文交给客户端大模型（最高准确率档）。
    """
    # 缺依赖时当场拒绝，别让用户白等十几秒定位气泡才看到失败
    if not os.path.isfile(VL_PY) or not os.path.isfile(VL_WORKER):
        raise HTTPException(status_code=503,
                            detail="极致精度（VLM）未安装：缺 .vlvenv 或 vl_worker.py。"
                                   "请安装漫画 VLM 依赖，或关掉「极致精度」用标准模式；"
                                   "要接近人工 accuracy 建议改用 engine=llm 大模型翻译。")
    data = await file.read()
    _save_upload(data)
    if len(HQ_TASKS) >= _HQ_KEEP:
        for k in list(HQ_TASKS)[: len(HQ_TASKS) - _HQ_KEEP + 1]:
            HQ_TASKS.pop(k, None)
    tid = uuid.uuid4().hex[:12]
    HQ_TASKS[tid] = {"status": "queued", "stage": "排队中", "done": 0, "total": 0,
                     "created": time.time()}
    threading.Thread(target=_hq_job, args=(tid, data, render, lang, translate), daemon=True).start()
    return {"success": True, "task_id": tid, "poll": f"/ocr/hq/{tid}"}


@app.get("/ocr/hq/{task_id}")
def ocr_hq_status(task_id: str):
    st = HQ_TASKS.get(task_id)
    if not st:
        raise HTTPException(status_code=404, detail="任务不存在或已清理")
    out = {k: v for k, v in st.items() if k != "result"}
    if st.get("status") == "done" and "result" in st:
        out["result"] = st["result"]
    return out


class B64Request(BaseModel):
    image: str  # 纯 base64，或 data:image/...;base64,xxx


@app.post("/ocr/base64")
async def ocr_base64(req: B64Request):
    """base64 图片识别，方便脚本 / 前端调用。"""
    s = req.image
    if "," in s and s.strip().startswith("data:"):
        s = s.split(",", 1)[1]
    try:
        data = base64.b64decode(s)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"base64 解码失败: {e}")
    _save_upload(data)
    try:
        return recognize(data)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


# --------------------------- Web 界面 ---------------------------
HTML_PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>漫画 OCR 翻译</title>
<style>
  :root{--bg:#0f1115;--card:#1a1d24;--line:#2a2f3a;--txt:#e6e8ee;--sub:#9aa2b1;--acc:#4f8cff;--ok:#3ecf8e;--zh:#ffd479}
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--txt);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;line-height:1.6}
  .wrap{max-width:920px;margin:0 auto;padding:32px 20px 60px}
  h1{font-size:22px;margin:0 0 4px}
  .sub{color:var(--sub);font-size:13px;margin:0 0 24px}
  .card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:22px;margin-bottom:18px}
  .drop{border:2px dashed var(--line);border-radius:12px;padding:38px 20px;text-align:center;cursor:pointer;transition:.2s;color:var(--sub)}
  .drop:hover,.drop.drag{border-color:var(--acc);background:#1c2333;color:var(--txt)}
  .drop b{color:var(--acc)}
  input[type=file]{display:none}
  .btn{display:inline-block;background:var(--acc);color:#fff;border:0;border-radius:9px;padding:10px 26px;font-size:15px;cursor:pointer;margin-top:14px}
  .btn.ghost{background:transparent;border:1px solid var(--line);color:var(--sub);padding:8px 16px;font-size:13px;margin-top:0}
  .btn:disabled{opacity:.4;cursor:not-allowed}
  .imgbox{margin-top:16px;display:none;text-align:center}
  .imgbox img{max-width:100%;max-height:150px;border-radius:8px;border:1px solid var(--line);opacity:.9}
  .shot{display:block;margin:0 auto;max-width:100%;max-height:320px;object-fit:contain;border-radius:8px;border:1px solid var(--line);background:#0b0d12;cursor:zoom-in}
  .shot.open{max-height:none}
  .shotwrap{overflow:hidden;display:none;margin-top:12px}
  #bubbles{max-height:560px;overflow:auto;padding-right:4px}
  .res-head{display:flex;justify-content:space-between;align-items:center;margin-bottom:14px;flex-wrap:wrap;gap:8px}
  .badge{background:#1e3a2c;color:var(--ok);font-size:12px;padding:3px 10px;border-radius:20px}
  .bubble{background:#141821;border:1px solid var(--line);border-left:3px solid var(--acc);border-radius:10px;padding:12px 16px;margin-bottom:10px}
  .zh{font-size:16px;color:var(--zh);font-weight:600;word-break:break-word}
  .en{font-size:12px;color:var(--sub);margin-top:5px;word-break:break-word}
  .meta{font-size:11px;color:#5f6b7d;margin-top:6px}
  .copybar{display:flex;gap:8px;align-items:center}
  textarea{width:100%;min-height:100px;background:#11141a;color:var(--txt);border:1px solid var(--line);border-radius:9px;padding:12px;font-size:14px;resize:vertical;margin-top:8px}
  .empty{color:var(--sub);text-align:center;padding:20px;font-size:14px}
  .spin{display:inline-block;width:14px;height:14px;border:2px solid var(--line);border-top-color:var(--acc);border-radius:50%;animation:r .7s linear infinite;vertical-align:-2px;margin-right:6px}
  @keyframes r{to{transform:rotate(360deg)}}
</style>
</head>
<body>
<div class="wrap">
  <h1>漫画 OCR 翻译</h1>
  <p class="sub">气泡识别 → 中文 · 支持 英 / 日 / 韩 自动检测 · 全离线翻译</p>

  <div class="card">
    <div class="drop" id="drop">点击选择漫画图片，或将图片拖拽到这里<br><b>英 / 日 / 韩漫画 · 支持长图 · JPG / PNG / WEBP</b></div>
    <input type="file" id="file" accept="image/*">
    <div class="imgbox" id="imgbox"><img id="preview" alt="预览"></div>
    <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
      <button class="btn" id="btn" disabled>识别并翻译</button>
      <button class="btn ghost" id="btnHq" disabled style="padding:10px 18px">极致精度（漫画专用模型，较慢）</button>
      <button class="btn ghost" id="reset" style="display:none;padding:10px 18px">清空</button>
    </div>
    <p class="sub" id="hqTip" style="margin:8px 0 0;display:none">将逐个气泡用漫画专用视觉模型重新识别，精度更高但每个气泡约 2~4 秒</p>
  </div>

  <div class="card" id="imageCard" style="display:none">
    <div class="res-head">
      <strong style="font-size:15px">🖼️ 汉化后的图片</strong>
      <div class="copybar">
        <button class="btn ghost" id="toggleImg">预览</button>
        <a class="btn ghost" id="dl" download="hanified.jpg">下载</a>
      </div>
    </div>
    <p class="sub" id="imgNote" style="margin:0"></p>
    <div class="shotwrap" id="shotwrap"><img class="shot" id="hanified" alt="汉化结果"></div>
  </div>

  <div class="card" id="resultCard" style="display:none">
    <div class="res-head">
      <strong style="font-size:15px">翻译结果</strong>
      <div class="copybar">
        <span class="badge" id="badge"></span>
        <button class="btn ghost" id="copy">复制译文</button>
      </div>
    </div>
    <div id="bubbles"></div>
    <textarea id="fulltext" readonly placeholder="完整译文..."></textarea>
  </div>
</div>

<script>
var drop=document.getElementById('drop'),file=document.getElementById('file'),
    btn=document.getElementById('btn'),imgbox=document.getElementById('imgbox'),
    preview=document.getElementById('preview'),rc=document.getElementById('resultCard'),
    badge=document.getElementById('badge'),fulltext=document.getElementById('fulltext'),
    bubblesEl=document.getElementById('bubbles'),copyBtn=document.getElementById('copy'), picked=null, lastTranslated='';

drop.onclick=function(){file.click()};
drop.ondragover=function(e){e.preventDefault();drop.classList.add('drag')};
drop.ondragleave=function(){drop.classList.remove('drag')};
drop.ondrop=function(e){e.preventDefault();drop.classList.remove('drag');if(e.dataTransfer.files[0])load(e.dataTransfer.files[0])};
file.onchange=function(){if(file.files[0])load(file.files[0])};

function load(f){
  if(!f.type.startsWith('image/')){alert('请选择图片文件');return}
  picked=f;
  var r=new FileReader();
  r.onload=function(e){preview.src=e.target.result;imgbox.style.display='block';btn.disabled=false;
    var hq=document.getElementById('btnHq');hq.disabled=false;document.getElementById('hqTip').style.display='block';
    rc.style.display='none';document.getElementById('imageCard').style.display='none';
    document.getElementById('reset').style.display='inline-block'};
  r.readAsDataURL(f);
}

function renderResult(d,tag){
  if(d.image_base64){
    var url='data:image/jpeg;base64,'+d.image_base64;
    document.getElementById('hanified').src=url;
    document.getElementById('dl').href=url;
    document.getElementById('imgNote').textContent='已回填 '+(d.render_stat&&d.render_stat.rendered||0)+' 个气泡（彩色拟声词与旁白保留原样）· 点「预览」查看，或直接下载';
    document.getElementById('imageCard').style.display='block';
    document.getElementById('shotwrap').style.display='none';
    document.getElementById('toggleImg').textContent='预览';
    document.getElementById('reset').style.display='inline-block';
  }
  var bs=(d.bubbles&&d.bubbles.length)?d.bubbles:(d.lines||[]).map(function(l){return {text:l.text,translated:l.text,score:l.score}});
  var langName={en:'英文',ja:'日文',ko:'韩文',zh:'中文'}[d.lang]||d.lang||'未知';
  badge.textContent=(tag?tag+' · ':'')+langName+' · '+bs.length+' 句';
  lastTranslated=d.translated||bs.map(function(b){return b.translated||b.text}).join('\n');
  fulltext.value=lastTranslated;
  bubblesEl.innerHTML='';
  if(bs.length){
    bs.forEach(function(b){
      var div=document.createElement('div');div.className='bubble';
      var zh=document.createElement('div');zh.className='zh';zh.textContent=b.translated||b.text;
      var en=document.createElement('div');en.className='en';en.textContent=b.text;
      var meta=document.createElement('div');meta.className='meta';
      meta.textContent='置信度 '+((b.score||0)*100).toFixed(0)+'%';
      div.appendChild(zh);div.appendChild(en);div.appendChild(meta);
      bubblesEl.appendChild(div);
    });
  }else{bubblesEl.innerHTML='<div class="empty">没有检测到文字</div>'}
  rc.style.display='block';
}

btn.onclick=function(){
  if(!picked)return;
  btn.disabled=true;btn.innerHTML='<span class="spin"></span>识别翻译中...';
  var fd=new FormData();fd.append('file',picked);
  fetch('/ocr?render=1',{method:'POST',body:fd}).then(function(r){return r.json().then(function(j){if(!r.ok)throw new Error(j.detail||'识别失败');return j})})
  .then(function(d){renderResult(d,'标准')})
  .catch(function(e){alert('出错了: '+e.message)}).finally(function(){
    btn.disabled=false;btn.textContent='识别并翻译';
  });
};

var hqBtn=document.getElementById('btnHq'),hqFails=0;
function hqReset(){hqBtn.textContent='极致精度（漫画专用模型，较慢）';hqBtn.disabled=false;btn.disabled=false;hqFails=0}

function pollHq(id){
  fetch('/ocr/hq/'+id).then(function(r){return r.json()}).then(function(s){
    hqFails=0;
    if(s.status==='error')throw new Error(s.error||'任务失败');
    if(s.status==='done'){
      renderResult(s.result,'极致精度');
      hqReset();
      return;
    }
    var txt=s.stage||'处理中';
    if(s.total>0)txt+=' '+s.done+'/'+s.total;
    hqBtn.innerHTML='<span class="spin"></span>'+txt;
    setTimeout(function(){pollHq(id)},1500);
  }).catch(function(e){
    // 网关对单次长请求可能超时，任务仍在后台跑：容忍若干次失败后继续轮询
    hqFails++;
    if(hqFails<=8){setTimeout(function(){pollHq(id)},3000);return}
    alert('出错了: '+e.message);hqReset();
  });
}

hqBtn.onclick=function(){
  if(!picked)return;
  hqBtn.disabled=true;btn.disabled=true;hqBtn.innerHTML='<span class="spin"></span>提交中...';
  var fd=new FormData();fd.append('file',picked);
  fetch('/ocr/hq?render=1',{method:'POST',body:fd}).then(function(r){return r.json()}).then(function(j){
    if(!j.task_id)throw new Error(j.detail||'提交失败');
    pollHq(j.task_id);
  }).catch(function(e){alert('出错了: '+e.message);hqReset()});
};

copyBtn.onclick=function(){
  if(!lastTranslated)return;
  navigator.clipboard.writeText(lastTranslated).then(function(){copyBtn.textContent='已复制';setTimeout(function(){copyBtn.textContent='复制译文'},1500)});
};

var resetBtn=document.getElementById('reset'), toggleBtn=document.getElementById('toggleImg'),
    hanifiedImg=document.getElementById('hanified'), shotwrap=document.getElementById('shotwrap');

function clearAll(){
  picked=null;file.value='';preview.removeAttribute('src');imgbox.style.display='none';
  hanifiedImg.removeAttribute('src');document.getElementById('dl').removeAttribute('href');
  document.getElementById('imageCard').style.display='none';shotwrap.style.display='none';
  rc.style.display='none';bubblesEl.innerHTML='';fulltext.value='';lastTranslated='';
  btn.disabled=true;hqBtn.disabled=true;
  document.getElementById('hqTip').style.display='none';
  resetBtn.style.display='none';
  toggleBtn.textContent='预览';hanifiedImg.classList.remove('open');
}

resetBtn.onclick=clearAll;

toggleBtn.onclick=function(){
  var hidden=(shotwrap.style.display!=='block');
  if(hidden){shotwrap.style.display='block';hanifiedImg.classList.add('open');toggleBtn.textContent='收起'}
  else{shotwrap.style.display='none';hanifiedImg.classList.remove('open');toggleBtn.textContent='预览'}
};

hanifiedImg.onclick=function(){
  if(!this.classList.contains('open')){this.classList.add('open');shotwrap.style.display='block';toggleBtn.textContent='收起'}
};
</script>
</body>
</html>"""


@app.get("/", response_class=HTMLResponse)
def index():
    # 不缓存，避免浏览器/代理拿到旧版页面
    return HTMLResponse(content=HTML_PAGE, headers={"Cache-Control": "no-store, max-age=0", "Pragma": "no-cache"})


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port, workers=1, log_level="info")
