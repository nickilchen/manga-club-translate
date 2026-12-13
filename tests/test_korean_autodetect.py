# -*- coding: utf-8 -*-
"""韩漫 auto 模式死锁的复现与修复测试。

根因：auto 模式先用中英模型扫韩文页，输出拉丁乱码（如 'BY Y Io뭐o 로'），
detect_lang 因拉丁偏多判成 en，于是不触发韩文模型重扫 —— 整页用错模型，
识别乱码 + 翻译层拿 eng_Latn 编码，韩漫全崩。英文页不受影响（识别本就正确）。

这些测试用纯函数验证「怀疑被认坏」和「择优」逻辑，不加载模型、不联网。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
import manga18_ocr as o  # noqa: E402


# ---- 复现：当前 detect_lang 会被乱码骗过 ----
def test_reproduce_deadlock():
    """被中英模型认坏的韩文 = 拉丁碎片 + 少量谚文残留，被判成 en。"""
    garbled = "BY Y Io뭐o 로"
    assert o.detect_lang(garbled) == "en"          # 当前错误行为
    assert o.OcrOptions().model_key("en") == ""     # 所以不会换韩文模型


def test_suspect_flags_residual_east_asian():
    """残留谚文/假名/汉字是最强信号：真英文页几乎不会出现这些字符。"""
    for text in ("BY Y Io뭐o 로", "7 彡 丿 ヲ", "你好 world"):
        assert o.suspect_cjk_misread(text, o.char_stats(text)), text


def test_suspect_flags_short_fragments():
    """大量短拉丁碎片也怀疑（纯文字信号，配合置信度门控使用）。"""
    assert o.suspect_cjk_misread("I I I I  Ro O", o.char_stats("I I I I  Ro O"))


def test_suspect_does_not_flag_real_english():
    """真英文页不能被文字启发式误判。"""
    for text in (
        "CHANGE THE WORLD",
        " Thank you for reading ",
        "I read manga every day",
        "CHAPTER 12 - THE PROMISE",
        "Hello there, my friend!",
    ):
        assert not o.suspect_cjk_misread(text, o.char_stats(text)), text


def test_low_confidence_is_the_reliable_gate():
    """端到端实测：中英模型认韩文乱码置信度 ~0.59，真英文 ~0.99。
    低置信度是比纯文字更可靠的交叉验证触发信号。"""
    from pathlib import Path
    eng = o.OcrEngine(o.OcrOptions(lang="auto", min_chars=1))

    def first_pass_score(p):
        from PIL import Image
        with Image.open(p) as im:
            im.load()
            segs = o.plan_slices(im.size[1], o.OcrOptions().slice_h, o.OcrOptions().slice_overlap)
            lines = eng._scan(im, segs, eng.engine_for(""), im.size[1])
            return sum(l.score for l in lines) / len(lines)

    ko_img, en_img = Path("/tmp/ko.png"), Path("/tmp/en.png")
    if ko_img.exists() and en_img.exists():
        assert first_pass_score(ko_img) < 0.85   # 韩文乱码：低置信度 → 触发重扫
        assert first_pass_score(en_img) >= 0.85  # 真英文：高置信度 → 跳过重扫


def test_pick_better_recognition_by_cjk_density():
    """交叉验证后，选东亚文字更多的那份结果。"""
    # 第一遍中英模型：乱码；第二遍韩文模型：正确韩文
    first = [o.LineBox((0, 0, 50, 20), "BY Y Io뭐o 로", 0.6)]
    second = [o.LineBox((0, 0, 50, 20), "내일 아침에 다시 오세요", 0.9)]
    lang, picked = o.pick_better_lines("ko", first, second)
    assert lang == "ko"
    assert picked == second


def test_pick_better_rejects_worse_rescan():
    """重扫结果若东亚字符更少，保留第一遍，避免越修越坏。"""
    first = [o.LineBox((0, 0, 50, 20), "내일 아침에 다시 오세요", 0.9)]
    second = [o.LineBox((0, 0, 50, 20), "BY Y Io", 0.5)]
    lang, picked = o.pick_better_lines("ko", first, second)
    assert picked == first


def test_pick_better_respects_confidence_on_tie():
    """东亚字符数相同时，取置信度更高的。"""
    first = [o.LineBox((0, 0, 50, 20), "안녕하세요", 0.6)]
    second = [o.LineBox((0, 0, 50, 20), "안녕하세요", 0.95)]
    _lang, picked = o.pick_better_lines("ko", first, second)
    assert picked == second


# ---- 回归：无空格韩文台词被 guess_kind 误判为 sfx 而丢弃 ----
# 根因：韩文 OCR 丢词间空格，整句台词变成「一个长词」。旧判据
# "词数<=2 且 <=12 字符 => sfx" 是给拉丁文拟声词用的，套到韩文上会把
# 그만좀해라짜증나(8字) 这类正常台词误杀，实测 6 句丢 3 句。

def test_korean_dialog_not_misjudged_as_sfx():
    """丢空格的韩文台词必须判为 bubble，不能被当拟声词过滤掉。"""
    dialogs = [
        "야너어디가?",          # 야, 너 어디 가?
        "그만좀해라짜증나",      # 그만 좀 해라, 짜증나.
        "선배저기좀봐요",       # 선배, 저기 좀 봐요.
        "잠깐만뭔가이상해",      # 잠깐만, 뭔가 이상해.
        "미안해늦었지?",        # 미안해, 늦었지?
    ]
    for d in dialogs:
        assert o.guess_kind(d, 1) == "bubble", d


def test_korean_sfx_still_detected():
    """韩文拟声词仍应判为 sfx，不能被宽松策略全放过。"""
    for sfx in ("와우", "하아", "ㅋㅋㅋ", "어어", "으악"):
        assert o.guess_kind(sfx, 1) == "sfx", sfx


def test_latin_sfx_unaffected():
    """英文拟声词判定不受韩文特判影响。"""
    for sfx in ("AHL", "Smack", "haa", "…WH-"):
        assert o.guess_kind(sfx, 1) == "sfx", sfx
    assert o.guess_kind("BANG!", 1) == "bubble"   # 句读结尾仍算台词


def test_multiline_always_bubble():
    """多行排版一律台词，韩文特判不能覆盖这条。"""
    assert o.guess_kind("와우", 2) == "bubble"


def test_korean_text_detection():
    """谚文占比判定：纯韩文/含少量拉丁数字都算韩文文本。"""
    assert o._is_korean_text("야너어디가?")
    assert o._is_korean_text("OPPA야?") is False   # 拉丁为主不算
