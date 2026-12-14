# -*- coding: utf-8 -*-
"""韩文译文输出修正回归：主程序 localmt/llm/vision 链路共用的保守修正。

对齐四项目（manga-image-translator / BallonsTranslator 等）的术语表思路：
修复 NLLB-600M 几乎必错的一批韩漫高频词，同时保证不误伤正确译文和英日页。
"""
import manga18_translate as tr


# -- 已知误译修正 ---------------------------------------------------------

def test_senpai_not_captain():
    """上一轮诊断：선배 被 NLLB 翻成「船长」；小模型还会翻成「学长」。"""
    assert tr.fix_korean_zh("선배, 저기 좀 봐요", "船长,看看那边") == "前辈,看看那边"
    assert tr.fix_korean_zh("선배, 저기 좀 봐요", "学长，你看那边") == "前辈，你看那边"


def test_wait_not_one_hour():
    """上一轮诊断：잠깐만 被翻成「一个小时」。"""
    assert tr.fix_korean_zh("잠깐만, 뭔가 이상해", "一个小时,有点奇怪") == "等等,有点奇怪"


def test_jjungna_not_liar():
    """整句替换，不能产出「你是个烦死了」这种病句。"""
    assert tr.fix_korean_zh("그만 좀 해라, 짜증나", "住手,你是个骗子") == "住手,烦死了"


def test_polite_fix():
    assert tr.fix_korean_zh("괜찮아요", "没有问题。") == "没关系"


# -- 保守性：原文没对应词就不改 -------------------------------------------

def test_no_source_term_keeps_captain():
    """真·船长场景（原文是 선장）不该被改成「前辈」。"""
    assert tr.fix_korean_zh("배의 선장이다", "船长来了") == "船长来了"


def test_correct_translation_untouched():
    """模型已经翻对的情况，修正函数必须幂等。"""
    assert tr.fix_korean_zh("선배, 저기 좀 봐요", "前辈,看看那边") == "前辈,看看那边"


def test_empty_input():
    assert tr.fix_korean_zh("선배", "") == ""


# -- 乱码清理 + 去重 -------------------------------------------------------

def test_strip_pua_garbage():
    assert "\ue000" not in tr.fix_korean_zh("선배", "前辈\ue000\ue001")


def test_dedupe_repeated_line():
    assert tr.fix_korean_zh("야", "喂 喂 喂") == "喂"


# -- 视觉引擎 prompt 含韩文专项规则 ---------------------------------------

def test_vision_prompt_has_korean_rules():
    """视觉引擎 SYSTEM_PROMPT 必须带韩文专项规则（此前只有 llm 引擎有）。"""
    p = tr.SYSTEM_PROMPT
    assert "韩语专项" in p
    for kw in ("선배", "잠깐만", "오빠", "敬语", "半语"):
        assert kw in p, kw
