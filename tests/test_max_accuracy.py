# -*- coding: utf-8 -*-
"""最高准确率档的链路回归：VLM 只识别原文 → 大模型翻译。

不下载模型、不起真 VLM：用假的 bridge 引擎返回「VLM 原文（译文留空）」，
假的翻译器接手，验证 `_ask_page_llm_hq` 把两段正确串起来；同时验证桥接层
在 `hq_translate=False` 时会保留无译文的原文块（否则 LLM 根本拿不到字）。
"""
from __future__ import annotations

from pathlib import Path

import pytest

import manga18_translate as tr
import manga_ocr_bridge as bridge


class _FakeCfg:
    proxy = ""


class _FakeRender:
    translate_sfx = True


class _FakeMT:
    def __init__(self):
        self.seen_src = None
        self.seen_texts = None

    def translate(self, texts, src):
        self.seen_src = src
        self.seen_texts = list(texts)
        return ["明天早上请再来。"] * len(texts)

    def flush(self):
        pass

    def summary(self):
        return "fake"


class _FakeHqEngine:
    """模拟开了 translate=0 的 HQ 服务：只给原文，译文留空。"""

    def read_page_bytes(self, data, name, **kw):
        return "ko", [((10, 10, 380, 81), "내일아침에다시오세요.", "")], 1, None


class _Opt:
    llm_hq = True
    engine = "llm"
    engine_fallback = False
    local_url = "http://x"
    ocr_lang = "ko"
    render = _FakeRender()


def _page() -> Path:
    p = Path(__file__).resolve().parent / "sample_page.png"
    assert p.is_file(), f"缺测试图片：{p}"
    return p


def test_hq_raw_rows_keep_untranslated():
    """translate=0 的 HQ 结果，result_to_rows 必须保留无译文块。"""
    obj = {"lang": "ko", "bubbles": [
        {"box": [[0, 0], [100, 40]], "text": "내일 아침에 다시 오세요.", "translated": ""},
    ]}
    rows = bridge.result_to_rows(obj, (720, 1000), allow_no_zh=True)
    assert len(rows) == 1
    assert rows[0][1] == "내일 아침에 다시 오세요."
    assert rows[0][2] == ""

    # 默认仍丢弃（别改变标准档行为）
    assert bridge.result_to_rows(obj, (720, 1000), allow_no_zh=False) == []


def test_hq_raw_tag_isolated():
    """开/关 HQ 原文，缓存键必须不同，否则会串译文。"""
    a = bridge.LocalOptions(hq=True, hq_translate=True)
    b = bridge.LocalOptions(hq=True, hq_translate=False)
    assert a.tag() != b.tag()
    assert "raw" in b.tag()


def test_llm_hq_chains_vlm_text_to_llm():
    t = tr.Translator(None, _FakeCfg(), log=lambda m: None)
    t._local = _FakeHqEngine()
    mt = _FakeMT()
    t._mt = mt

    lang, blocks, n = t._ask_page_llm_hq(_page(), _Opt())

    assert lang == "ko" and n == 1
    assert mt.seen_src == "ko"
    assert mt.seen_texts == ["내일아침에다시오세요."]
    assert len(blocks) == 1
    assert blocks[0].text == "내일아침에다시오세요."
    assert blocks[0].zh == "明天早上请再来。"
    assert blocks[0].box == (10, 10, 380, 81)


def test_llm_hq_falls_back_when_service_down():
    """VLM 服务不可用时按 engine_fallback 退回 RapidOCR+LLM，不整章崩。"""
    class _Down(_FakeHqEngine):
        def read_page_bytes(self, data, name, **kw):
            raise bridge.BridgeError("connect refused")

    t = tr.Translator(None, _FakeCfg(), log=lambda m: None)
    t._local = _Down()
    t._mt = _FakeMT()

    class DownOpt(_Opt):
        engine_fallback = True

    called = {}

    def fake_ocr(path, opt):
        called["yes"] = True
        return "ko", [], 1

    t._ask_page_ocr = fake_ocr
    t._ask_page_llm_hq(_page(), DownOpt())
    assert called.get("yes") is True


def test_llm_hq_engine_tag_differs_from_plain_llm():
    """llm_hq 要进缓存键，否则会和普通 llm 档串缓存。"""
    a = tr.TranslateOptions(engine="llm", llm_model="m", llm_hq=False)
    b = tr.TranslateOptions(engine="llm", llm_model="m", llm_hq=True)
    assert a.engine_tag != b.engine_tag
