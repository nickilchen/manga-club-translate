# -*- coding: utf-8 -*-
"""多语言 OCR 识别封装：根据检测到的语种，用对应的 rec 模型识别。
- 中英文：用 RapidOCR 内置 ch_PP-OCRv4
- 日语：japan_PP-OCRv4_rec + japan_dict
- 韩语：korean_PP-OCRv4_rec + korean_dict
"""
import os
import re
import copy
import logging

import numpy as np

log = logging.getLogger("ocr.multilang")

PKG_DIR = os.path.dirname(os.path.abspath(__file__))
MODELS_DIR = os.path.join(PKG_DIR, "models")
RAPID_PKG = None

# 语言代码
LANG_EN = "en"
LANG_ZH = "zh"
LANG_JA = "ja"
LANG_KO = "ko"


# 水印/站点名：这些拉丁字母不代表页面正文语种。漫画页顶上常印一整排，
# 旧版检测一看「拉丁占七成」就判 en，韩文页于是拿中英模型去认谚文，全乱了。
_WATERMARK_RE = re.compile(
    r"(?:manga|manhwa|webtoon|scanlat|scan|raw|team|comic|chapter|page|"
    r"translat|proofread|edit|upload|www\.|\.com|\.net|\.org|http)", re.I)
_KO_JAMO = re.compile(r"[\u1100-\u11ff\u3130-\u318f]")


def _detect_lang(text: str) -> str:
    """根据初始化文本判断漫画主要语种。返回 zh/ja/ko/en。"""
    has_kana = bool(re.search(r"[\u3040-\u30ff]", text))
    has_hangul = bool(re.search(r"[\uac00-\ud7af\u1100-\u11ff]", text)
                      or _KO_JAMO.search(text))
    has_han = bool(re.search(r"[\u4e00-\u9fff]", text))
    has_latin = bool(re.search(r"[A-Za-z]", text))
    if has_kana:
        return LANG_JA
    if has_hangul:
        return LANG_KO
    if has_han and not has_latin:
        return LANG_ZH
    return LANG_EN


def normalize_korean(text: str) -> str:
    """韩文 OCR 结果清洗。只做确定安全的变换，不改词义。

    · 兼容 jamo（U+3130~318F）合成到完整音节，不然翻译模型认不出；
    · 全角标点归一到半角（NLLB 只见过半角）；
    · 逗号/句号后紧跟谚文时补一个空格，PP-OCR 常把「해라,짜증나」连在一起；
    · 行尾多余的空行、连续点号收敛成省略号。
    """
    if not text:
        return text
    import unicodedata
    s = unicodedata.normalize("NFC", text)
    s = s.translate(str.maketrans({
        "，": ",", "。": ".", "？": "?", "！": "!",
        "：": ":", "；": ";", "｡": ".", "､": ",",
    }))
    s = re.sub(r"([,.;!?])([\uac00-\ud7af])", r"\1 \2", s)
    s = re.sub(r"\.{2,}", "…", s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    return s.strip()


def join_korean_lines(parts) -> str:
    """同一气泡内多行合成一句：该断的地方补空格，标点后直接接。

    直接 "".join 会把「그만 좀 해라」+「짜증나」拼成「해라짜증나」，
    翻译模型会把两个词当成一个词；一律加空格又会让「…해요」+「?」变成
    「…해요 ?」。按前一行结尾的标点决定即可。
    """
    out = ""
    for part in parts:
        t = normalize_korean(str(part))
        if not t:
            continue
        if out and not re.search(r"[…~\-]$", out) and not re.match(r"^[,.;!?…]", t):
            out += " "
        out += t
    return normalize_korean(out)


class MultiLangOCR:
    """封装多个 RapidOCR 引擎，按语种切换 rec 模型。"""

    def __init__(self):
        global RAPID_PKG
        from rapidocr_onnxruntime import RapidOCR
        import rapidocr_onnxruntime as rp
        RAPID_PKG = rp
        self.engines = {}
        # 中英日引擎：PP-OCRv5 server 统一模型（简中/繁中/英/日，精度更高）
        # 韩文引擎：PP-OCRv5 korean 专用模型
        self._custom_configs = {
            LANG_EN: ("v5_server/rec.onnx", "v5_server/dict.txt"),
            LANG_JA: ("v5_server/rec.onnx", "v5_server/dict.txt"),
            LANG_KO: ("v5_korean/rec.onnx", "v5_korean/dict.txt"),
        }
        # en/ja 共用 v5 server 引擎，避免重复加载 80MB 模型
        self.engines[LANG_EN] = self._build_custom_engine(LANG_EN)
        self.engines[LANG_JA] = self.engines[LANG_EN]

    def _fallback_engine(self):
        """内置 mobile 中英引擎（无自定义模型时的兜底）。"""
        from rapidocr_onnxruntime import RapidOCR
        try:
            return RapidOCR(det_limit_side_len=960, det_limit_type="max", text_score=0.5,
                            use_det=True, use_cls=False, use_rec=True)
        except TypeError:
            return RapidOCR()

    def _build_custom_engine(self, lang):
        rel_model, rel_dict = self._custom_configs[lang]
        model_path = os.path.join(MODELS_DIR, rel_model)
        dict_path = os.path.join(MODELS_DIR, rel_dict)
        if not (os.path.exists(model_path) and os.path.exists(dict_path)):
            log.warning(f"{lang} 识别模型缺失，回退内置引擎")
            return self.engines.get(LANG_EN) or self._fallback_engine()
        import yaml
        cfg_path = os.path.join(RAPID_PKG.__path__[0], "config.yaml")
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = yaml.safe_load(f)
        cfg = copy.deepcopy(cfg)
        # GPU：容器里用 --gpus all + onnxruntime-gpu 时，把 MANGA_DEVICE=cuda
        # （或 OCR_USE_CUDA=1）传给服务即可；没装 CUDA 版 ORT 时 RapidOCR 会
        # 自己回落到 CPU，不会因为这一行崩掉。
        use_cuda = (os.environ.get("MANGA_DEVICE", "").strip().lower() == "cuda"
                    or os.environ.get("OCR_USE_CUDA", "").strip().lower()
                    in ("1", "true", "yes", "on"))
        for sec in ("Det", "Cls", "Rec"):
            if sec in cfg:
                cfg[sec]["use_cuda"] = bool(use_cuda)
        if use_cuda:
            log.info("OCR 请求 CUDA（onnxruntime-gpu 未装时会自动回落 CPU）")
        # model_path 用绝对路径（update_model_path 用 root_dir/ 拼接，绝对路径会覆盖）
        cfg["Det"]["model_path"] = os.path.join(RAPID_PKG.__path__[0], "models/ch_PP-OCRv4_det_infer.onnx")
        cfg["Cls"]["model_path"] = os.path.join(RAPID_PKG.__path__[0], "models/ch_ppocr_mobile_v2.0_cls_infer.onnx")
        cfg["Rec"]["model_path"] = model_path
        # 强制禁用 cls
        cfg["Global"]["use_cls"] = False
        # 字典路径（RapidOCR 1.4.x 识别器读取 rec_keys_path）
        cfg["Rec"]["rec_keys_path"] = dict_path
        # 写到临时 yaml，传 config_path
        tmp_yaml = os.path.join(MODELS_DIR, f"config_{lang}.yaml")
        with open(tmp_yaml, "w", encoding="utf-8") as f:
            yaml.safe_dump(cfg, f, allow_unicode=True)
        from rapidocr_onnxruntime import RapidOCR
        try:
            eng = RapidOCR(config_path=tmp_yaml)
        except Exception as e:
            log.warning(f"{lang} 自定义引擎构建失败: {e}，回退内置引擎")
            return self.engines.get(LANG_EN) or self._fallback_engine()
        log.info(f"OCR 引擎[{lang}] 初始化成功 (model={rel_model})")
        return eng

    def get_engine(self, lang):
        # zh 与 en 共用中英引擎
        if lang in (LANG_ZH, LANG_EN):
            return self.engines[LANG_EN]
        if lang in self.engines:
            return self.engines[lang]
        eng = self._build_custom_engine(lang)
        self.engines[lang] = eng
        return eng

    def detect_language(self, data: bytes, hint: str = "") -> str:
        """多引擎采样判断语种。

        旧版只看顶部 1/4，韩漫封面/页眉常有 MANGA18.COM 这类水印，拉丁字母
        一占多数就判成 en，正文谚文全交给中英模型乱认。现在：
          · 把顶部 / 中部 / 底部三条拼成一张采样图，三个引擎各跑一次（成本不变）；
          · 判 en 之前先剔掉水印行，且谚文/假名有实锤时优先正文语种；
          · hint 由调用方显式指定（已知是韩站就传 ko），优先级最高。
        """
        hint = (hint or "").strip().lower()
        if hint.startswith(("ko", "kr")):
            return LANG_KO
        if hint.startswith(("ja", "jp")):
            return LANG_JA
        if hint.startswith("zh"):
            return LANG_ZH
        if hint.startswith("en"):
            return LANG_EN

        import cv2
        arr = np.frombuffer(data, dtype=np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if img is None:
            return LANG_EN
        h, w = img.shape[:2]
        band = max(140, min(h // 3, 420))
        ys = [0, max(0, (h - band) // 2), max(0, h - band)]
        sample = np.vstack([img[y:y + band] for y in ys])

        def sample_text(eng):
            try:
                r, _ = eng(sample)
            except Exception:
                return ""
            if not r:
                return ""
            # 水印单独成行时不能算正文证据
            return "".join(str(item[1]) for item in r[:30]
                           if not _WATERMARK_RE.search(str(item[1])))

        txt_en = sample_text(self.engines[LANG_EN])
        txt_ja = sample_text(self.get_engine(LANG_JA))
        txt_ko = sample_text(self.get_engine(LANG_KO))
        kana = len(re.findall(r"[\u3040-\u30ff]", txt_ja))
        hangul = len(re.findall(r"[\uac00-\ud7af\u1100-\u11ff]", txt_ko)) \
            + len(_KO_JAMO.findall(txt_ko))
        letters = [c for c in txt_en if c.isalpha()]
        latin = sum(1 for c in letters if ord(c) < 128)
        han = len(re.findall(r"[\u4e00-\u9fff]", txt_en))
        log.info(f"语种采样: 假名={kana} 谚文={hangul} 汉字={han} "
                 f"(ko文本={txt_ko[:30]!r}, en文本={txt_en[:30]!r})")

        # 谚文/假名是「正文确实写了这种字」的硬证据，优先于拉丁占比
        if kana >= 2:
            return LANG_JA
        if hangul >= 2:
            return LANG_KO
        if letters and latin / len(letters) > 0.7:
            return LANG_EN
        if han >= 1:
            return LANG_ZH
        return LANG_EN


if __name__ == "__main__":
    import cv2
    ocr = MultiLangOCR()
    for lang, f in [("ja", "/tmp/test_jp.png"), ("ko", "/tmp/test_ko.png")]:
        eng = ocr.get_engine(lang)
        r, _ = eng(f)
        print(f"--- {lang} ---")
        if r:
            for box, text, score in r:
                print(f"  [{score:.2f}] {text}")
        else:
            print("  (空)")
