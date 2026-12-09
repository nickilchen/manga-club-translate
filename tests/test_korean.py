# -*- coding: utf-8 -*-
"""韩语链路回归：识别、语种判定、文本清洗、译文后处理、缓存键。

这些用例都不需要下载模型，跑得快；真正吃模型的端到端验证在 docs/KOREAN.md。
"""
from __future__ import annotations

import zipfile

import pytest

import ko_fix
import manga18_local_translate as localmt
import manga_ocr_bridge as bridge
import ocr_multilang as ml


# -- 语种判定 -------------------------------------------------------------

@pytest.mark.parametrize("text,expect", [
    ("야, 너 어디 가?", "ko"),
    ("안녕하세요. 오늘 날씨가 좋네요.", "ko"),
    ("한국어 테스트", "ko"),       # 分离 jamo
    ("こんにちは、今日はいい天気ですね。", "ja"),
    ("你好，今天天气很好。", "zh"),
    ("Where are you going?", "en"),
])
def test_detect_lang(text, expect):
    assert ml._detect_lang(text) == expect


def test_watermark_does_not_force_english():
    """页眉一整排 MANGA18.COM 不能把韩文正文判成英文。"""
    txt = "MANGA18.COM SCANLATION TEAM 야 너 어디 가"
    assert ml._detect_lang(txt) == "ko"


# -- 文本清洗 -------------------------------------------------------------

def test_normalize_korean_spacing():
    assert ml.normalize_korean("그만 좀 해라,짜증나") == "그만 좀 해라, 짜증나"
    assert ml.normalize_korean(" 내일  아침에..") == "내일 아침에…"


def test_normalize_korean_composes_jamo():
    out = ml.normalize_korean("한국어")
    assert out == "한국어"


def test_join_korean_lines():
    assert ml.join_korean_lines(["그만 좀 해라,", "짜증나"]) == "그만 좀 해라, 짜증나"
    assert ml.join_korean_lines(["내일 아침에", "다시 오세요."]) == \
        "내일 아침에 다시 오세요."


# -- 译文后处理 -----------------------------------------------------------

def test_dedupe_repeated():
    assert ko_fix.dedupe_repeated("嘿,你要去哪里? 嘿,你要去哪里? 嘿,你要去哪里?") == \
        "嘿,你要去哪里?"
    assert ko_fix.dedupe_repeated("abab") == "ab"
    assert ko_fix.dedupe_repeated("只说一次") == "只说一次"


def test_strip_garbage():
    assert ko_fix.strip_garbage("\ue707\ue0a4或\ue01d笵") == "或笵"
    assert ko_fix.strip_garbage("\ue707\ue0a4") == ""


def test_term_fix_requires_source_term():
    """原文没有 선배 时，译文里的「船长」必须原样保留（可能是真船长）。"""
    assert ko_fix.fix_korean_translation("선배, 저기 좀 봐요.", "船长,请看看") == \
        "前辈,请看看"
    assert ko_fix.fix_korean_translation("배의 선장이다.", "船长来了") == "船长来了"


def test_term_fix_for_wait_and_polite():
    assert ko_fix.fix_korean_translation("잠깐만, 뭔가 이상해.", "待点,有点奇怪") == \
        "等等,有点奇怪"
    assert ko_fix.fix_korean_translation("괜찮아요.", "没有问题。") == "没关系"


# -- 离线翻译源语言 -------------------------------------------------------

@pytest.mark.parametrize("src,sample,expect", [
    ("auto", "안녕하세요", "kor_Hang"),
    ("auto", "こんにちは", "jpn_Jpan"),
    ("auto", "你好", "zho_Hans"),
    ("auto", "hello", "eng_Latn"),
    ("ko", "안녕하세요", "kor_Hang"),   # 显式语种优先
    ("", "야, 너 어디 가?", "kor_Hang"),
])
def test_source_tag(src, sample, expect):
    assert localmt._source_tag(src, sample) == expect


# -- 模型校验 -------------------------------------------------------------

def _make_bin(path, bad=False):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("archive/data.pkl", b"x" * 64)
        z.writestr("archive/data/0", b"y" * 256)
    if bad:
        raw = path.read_bytes()
        # 破坏 data/0 的内容，保留 central directory 和大小
        idx = raw.find(b"y" * 32)
        path.write_bytes(raw[:idx] + b"Z" * 256 + raw[idx + 256:])
    return path


def test_verify_model_file(tmp_path):
    from download_models import verify_model_file
    good = _make_bin(tmp_path / "good.bin")
    bad = _make_bin(tmp_path / "bad.bin", bad=True)
    assert verify_model_file(good)
    assert not verify_model_file(bad)
    assert not verify_model_file(tmp_path / "missing.bin")


# -- 桥接：强制语种 -------------------------------------------------------

def test_bridge_lang_alias_and_cache_key():
    assert bridge.LocalOptions(ocr_lang="korean")._lang_query() == "lang=ko"
    assert bridge.LocalOptions(ocr_lang="日本語")._lang_query() == ""  # 不认识就不传
    assert bridge.LocalOptions(ocr_lang="korean").tag() == \
        bridge.LocalOptions(ocr_lang="ko").tag()
    assert bridge.LocalOptions(ocr_lang="ko").tag() != \
        bridge.LocalOptions(ocr_lang="ja").tag()


def test_bridge_lang_in_url(monkeypatch):
    seen = {}

    class Fake:
        def __init__(self, url):
            seen["url"] = url

        def read(self):
            return b""

    monkeypatch.setattr(bridge.LocalClient, "_request", lambda self, url, *a, **k: Fake(url))
    monkeypatch.setattr(bridge.LocalClient, "_parse_result",
                        lambda self, raw: {"lang": "ko", "bubbles": [], "lines": []})
    eng = bridge.LocalClient(bridge.LocalOptions(url="http://x", ocr_lang="ko"),
                             log=lambda m: None)
    eng.recognize(b"fake")
    assert "lang=ko" in seen["url"]
