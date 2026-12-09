# -*- coding: utf-8 -*-
"""多语言离线翻译引擎（ comic OCR → 中文 ）。

语种路由：
  - 英文（拉丁字母）→ opus-mt-en-zh（本地神经翻译，配智能大小写恢复）
  - 日文（假名/汉字）→ NLLB-200-distilled-600M (jpn_Jpan → zho_Hans)
  - 韩文（谚文）    → NLLB-200-distilled-600M (kor_Hang → zho_Hans)
  - 已是中文        → 不翻译

所有模型本地离线加载，无需联网；失败自动降级，保证服务不中断。
"""
import os
import re
import logging

log = logging.getLogger("ocr.translate")

BASE = os.path.dirname(os.path.abspath(__file__))
MODELS_DIR = os.path.join(BASE, "models")
EN_MODEL_DIR = os.path.join(MODELS_DIR, "opus-mt-en-zh")
NLLB_DIR = os.path.join(MODELS_DIR, "nllb-200-distilled-600M")


def _model_ready(path: str) -> bool:
    """兼容 PyTorch bin 与 safetensors 两种权重格式。"""
    return (os.path.exists(os.path.join(path, "pytorch_model.bin"))
            or os.path.exists(os.path.join(path, "model.safetensors")))

# 各语种的 NLLB 语言代码
NLLB_LANGS = {
    "en": "eng_Latn",
    "ja": "jpn_Jpan",
    "ko": "kor_Hang",
    "zh": "zho_Hans",
}

# --- 引擎实例（懒加载）---
_opus_tk = None
_opus_mdl = None
_nllb_tk = None
_nllb_mdl = None
_init_done = {"opus": False, "nllb": False}


# ------------------------------------------------------------------
# 智能大小写恢复：漫画 OCR 输出全大写，直接翻译质量暴跌，先恢复句式
# ------------------------------------------------------------------
def smart_case(t: str) -> str:
    letters = [c for c in t if c.isalpha()]
    if not letters:
        return t
    upper = sum(1 for c in letters if c.isupper()) / len(letters)
    if upper < 0.75:
        return t  # 已是正常大小写
    t = t.lower()
    # 句首 / 句末标点后 / 换行后首字母大写
    t = re.sub(r"(^|[.!?]\s+|\n)\s*([a-z])", lambda m: m.group(1) + m.group(2).upper(), t)
    # 缩写与常见代词
    t = re.sub(r"\bi'(m|ll|ve|d)\b", lambda m: "I'" + m.group(1), t)
    t = re.sub(r"\b(can|don|won|shan)'(t)\b",
               lambda m: m.group(1)[0].upper() + m.group(1)[1:] + "'" + m.group(2), t)
    t = re.sub(r"\bi\b", "I", t)
    t = re.sub(r"\bit's\b", "It's", t, flags=re.I)
    for w in ["that's", "you're", "we're", "what's", "let's", "she's", "he's",
              "they're", "there's"]:
        t = re.sub(r"\b" + w + r"\b", w[0].upper() + w[1:], t, flags=re.I)
    return t


# ------------------------------------------------------------------
# 语种检测
# ------------------------------------------------------------------
def detect_lang(text: str) -> str:
    """根据文本字符判断语种：ja / ko / zh / en。
    优先级：假名 > 谚文 > 汉字 > 拉丁。
    """
    if re.search(r"[\u3040-\u30ff]", text):          # 平/片假名
        return "ja"
    if re.search(r"[\uac00-\ud7af\u1100-\u11ff]", text):  # 谚文
        return "ko"
    if re.search(r"[\u4e00-\u9fff]", text):           # 汉字
        return "zh"
    return "en"


def detect_doc_lang(texts) -> str:
    """综合多个气泡判断整篇文档的语种（少数服从多数的加权计数）。"""
    score = {"ja": 0, "ko": 0, "zh": 0, "en": 0}
    for t in texts:
        if not t:
            continue
        lang = detect_lang(t)
        # 假名/谚文是决定性证据，权重高
        if lang == "ja":
            score["ja"] += 3
        elif lang == "ko":
            score["ko"] += 3
        elif lang == "zh":
            score["zh"] += 2
        else:
            # 拉丁：数一数是否有成词英文
            score["en"] += 2 if len(re.findall(r"[A-Za-z]{3,}", t)) >= 1 else 1
    best = max(score, key=score.get)
    return best if score[best] > 0 else "en"


# ------------------------------------------------------------------
# 引擎初始化
# ------------------------------------------------------------------
def _init_opus():
    global _opus_tk, _opus_mdl, _init_done
    if _init_done["opus"]:
        return _opus_mdl is not None
    if not _model_ready(EN_MODEL_DIR):
        return False
    try:
        import torch
        from transformers import AutoTokenizer, AutoModelForSeq2SeqLM
        log.info("加载 opus-mt-en-zh ...")
        _opus_tk = AutoTokenizer.from_pretrained(EN_MODEL_DIR)
        _opus_mdl = AutoModelForSeq2SeqLM.from_pretrained(EN_MODEL_DIR)
        _opus_mdl.eval()
        _init_done["opus"] = True
        log.info("opus-mt-en-zh 加载完成")
        return True
    except Exception as e:
        log.warning(f"opus-mt 加载失败: {e}")
        _init_done["opus"] = True
        return False


def _init_nllb():
    global _nllb_tk, _nllb_mdl, _init_done
    if _init_done["nllb"]:
        return _nllb_mdl is not None
    if not _model_ready(NLLB_DIR):
        return False
    try:
        import torch
        from transformers import AutoTokenizer, AutoModelForSeq2SeqLM
        log.info("加载 NLLB-200-distilled-600M ...")
        _nllb_tk = AutoTokenizer.from_pretrained(NLLB_DIR)
        _nllb_mdl = AutoModelForSeq2SeqLM.from_pretrained(NLLB_DIR)
        _nllb_mdl.eval()
        _init_done["nllb"] = True
        # 权重下载中断时 PyTorch 旧格式 bin 可能仍能「加载成功」，但个别层是坏的：
        # 实测 decoder 最后一层 LayerNorm 全零，生成永远是空串——韩语看着像没翻出来。
        # 加载完立刻跑一句已知短句，空结果就直接判引擎不可用，别让整本书静默丢译文。
        probe = _generate_nllb(["안녕하세요."], "ko")
        if not probe or not probe[0].strip():
            log.error("NLLB 权重疑似损坏：测试句翻译结果为空。"
                      "请删除 models/nllb-200-distilled-600M 后重新下载（download_models.py --force-nllb）。")
            _nllb_mdl = None
            return False
        log.info("NLLB-200 加载完成")
        return True
    except Exception as e:
        log.warning(f"NLLB 加载失败: {e}")
        _init_done["nllb"] = True
        return False


def _needs_translate(text: str, src_lang: str) -> bool:
    if not text or not text.strip():
        return False
    if detect_lang(text) == "zh":
        return False
    if src_lang == "en" and detect_lang(text) != "en":
        return False
    if src_lang == "ja" and detect_lang(text) not in ("ja", "en"):
        return False
    if src_lang == "ko" and detect_lang(text) not in ("ko", "en"):
        return False
    return True


# ------------------------------------------------------------------
# 翻译主体
# ------------------------------------------------------------------
def _translate_en(texts):
    """英文 → 中文（opus-mt + 智能大小写恢复）。"""
    out = list(texts)
    if not _init_opus():
        return out
    import torch
    try:
        cased = [smart_case(t) for t in texts]
        enc = _opus_tk(cased, return_tensors="pt", padding=True, truncation=True, max_length=192)
        with torch.no_grad():
            gen = _opus_mdl.generate(**enc, max_length=192, num_beams=4, early_stopping=True)
        res = _opus_tk.batch_decode(gen, skip_special_tokens=True)
        return [r.strip() for r in res]
    except Exception as e:
        log.warning(f"opus 翻译失败: {e}")
        return out


def _clean_mt_input(text: str) -> str:
    """气泡文本送进 NLLB 前的清洗：换行在韩文里是断词点，直接喂会拆坏句子。"""
    s = (text or "").replace("\r", " ").replace("\n", " ").strip()
    s = re.sub(r"\s{2,}", " ", s)
    return s


def _generate_nllb(texts, src_lang):
    """假定模型已加载，直接生成。供正式翻译和加载自检共用。"""
    import torch
    tgt = NLLB_LANGS["zh"]
    #  transformers 4.x 里 src_lang 属性会在编码时自动补语言标签；
    #  5.x 的 TokenizersBackend 不再这么做，必须手动补，否则源语言 token 缺失，
    #  模型把韩文当无语种文本处理，译文乱成一团。
    tag = NLLB_LANGS[src_lang]
    _nllb_tk.src_lang = tag
    cleaned = [_clean_mt_input(t) for t in texts]
    enc = _nllb_tk(cleaned, return_tensors="pt", padding=True, truncation=True, max_length=192)
    tag_id = _nllb_tk.convert_tokens_to_ids(tag)
    if enc["input_ids"].shape[1] == 0 or enc["input_ids"][0][0].item() != tag_id:
        enc["input_ids"] = torch.cat([
            torch.full((enc["input_ids"].shape[0], 1), tag_id, dtype=torch.long),
            enc["input_ids"]], dim=1)
        enc["attention_mask"] = torch.cat([
            torch.ones((enc["attention_mask"].shape[0], 1), dtype=torch.long),
            enc["attention_mask"]], dim=1)
    bos = _nllb_tk.convert_tokens_to_ids(tgt)
    with torch.no_grad():
        gen = _nllb_mdl.generate(**enc, forced_bos_token_id=bos, max_length=192,
                                 num_beams=4, early_stopping=True)
    res = _nllb_tk.batch_decode(gen, skip_special_tokens=True)
    return [r.strip() for r in res]


def _translate_nllb(texts, src_lang):
    """日/韩 → 中文（NLLB-200）。"""
    out = list(texts)
    if src_lang not in NLLB_LANGS:
        return out
    if not _init_nllb():
        return out
    try:
        return _generate_nllb(texts, src_lang)
    except Exception as e:
        log.warning(f"NLLB 翻译失败: {e}")
        return out


def translate_batch(texts, src_lang=None):
    """批量翻译 → 中文列表。

    :param texts: 源文本列表
    :param src_lang: 源语种 en/ja/ko/zh；None 时自动检测整篇语种
    """
    if not texts:
        return []
    if src_lang is None:
        src_lang = detect_doc_lang(texts)
    log.info(f"翻译批次: {len(texts)} 条, 源语种={src_lang}")
    out = list(texts)
    if src_lang == "zh":
        return out
    # 只翻译需要翻译的条目
    todo = [i for i, t in enumerate(texts) if _needs_translate(t, src_lang)]
    if not todo:
        return out
    src = [texts[i] for i in todo]
    if src_lang == "en":
        res = _translate_en(src)
    elif src_lang in ("ja", "ko"):
        res = _translate_nllb(src, src_lang)
    else:
        res = src
    for i, zh in zip(todo, res):
        if src_lang == "ko":
            try:
                from ko_fix import fix_korean_translation
                zh = fix_korean_translation(texts[i], zh)
            except Exception as e:  # noqa: BLE001
                log.warning(f"韩语译文后处理跳过: {e}")
        out[i] = zh
    return out


def translate_one(text, src_lang=None):
    return translate_batch([text], src_lang)[0]


if __name__ == "__main__":
    import sys
    logging.basicConfig(level=logging.INFO)
    tests = [
        ("en", ["IT'S FINE...", "DOING THIS IN SOMEONE ELSE'S HOUSE.",
                "SEEING YOU TWO GET ALONG SO WELL..."]),
        ("ja", ["こんにちは、元気ですか？", "これはテストです。", "今日はいい天気ですね。"]),
        ("ko", ["안녕하세요? 어떻게 지내세요?", "이것은 테스트입니다.", "오늘 날씨가 좋네요."]),
    ]
    for lang, items in tests:
        print(f"=== {lang} ===")
        res = translate_batch(items, lang)
        for s, t in zip(items, res):
            print(f"  {s}\n    -> {t}")
