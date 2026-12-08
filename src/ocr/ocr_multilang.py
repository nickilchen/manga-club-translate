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


def _detect_lang(text: str) -> str:
    """根据初始化文本判断漫画主要语种。返回 zh/ja/ko/en。"""
    has_kana = bool(re.search(r"[\u3040-\u30ff]", text))
    has_hangul = bool(re.search(r"[\uac00-\ud7af\u1100-\u11ff]", text))
    has_han = bool(re.search(r"[\u4e00-\u9fff]", text))
    has_latin = bool(re.search(r"[A-Za-z]", text))
    if has_kana:
        return LANG_JA
    if has_hangul:
        return LANG_KO
    if has_han and not has_latin:
        return LANG_ZH
    return LANG_EN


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

    def detect_language(self, data: bytes) -> str:
        """多引擎采样判断语种。
        日文漫画含大量汉字，中英引擎只recognize到汉字会误判中文；
        因此用日/韩引擎各识别一小段，统计假名/谚文数量来定语种。
        """
        import cv2
        arr = np.frombuffer(data, dtype=np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if img is None:
            return LANG_EN
        h, w = img.shape[:2]
        # 取前 1/4 高度 + 中部，快速采样
        sample = img[: max(h // 4, 160)]

        def sample_text(eng):
            try:
                r, _ = eng(sample)
            except Exception:
                return ""
            if not r:
                return ""
            return "".join(str(item[1]) for item in r[:20])

        txt_en = sample_text(self.engines[LANG_EN])
        # 快速判定：英文拉丁字母占主导
        letters = [c for c in txt_en if c.isalpha()]
        latin = sum(1 for c in letters if ord(c) < 128)
        han = len(re.findall(r"[\u4e00-\u9fff]", txt_en))
        if letters and latin / len(letters) > 0.7:
            log.info(f"检测到语种: en (拉丁字母为主)")
            return LANG_EN

        # 怀疑是日/韩/中：用日韩引擎复检采样
        txt_ja = sample_text(self.get_engine(LANG_JA))
        txt_ko = sample_text(self.get_engine(LANG_KO))
        kana = len(re.findall(r"[\u3040-\u30ff]", txt_ja))
        hangul = len(re.findall(r"[\uac00-\ud7af\u1100-\u11ff]", txt_ko))
        log.info(f"语种采样: 假名={kana} 谚文={hangul} 汉字={han} "
                 f"(ja文本={txt_ja[:40]!r}, ko文本={txt_ko[:40]!r})")
        if kana >= 2:
            return LANG_JA
        if hangul >= 2:
            return LANG_KO
        if han >= 1 or any("\u4e00" <= c <= "\u9fff" for c in txt_en):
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
