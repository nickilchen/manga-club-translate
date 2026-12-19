#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v3.2 整页流水线接入的单元测试（不需要真模型、不需要联网）。

覆盖四层：
  1. 纯函数：韩文门控 / 拟声词词典 / 译文过滤 / 检测后处理 / 行分割 / mask / 排版
  2. V3Engine：模型状态与 check()、擦除（无 SAM/LaMa 时的降级路径）
  3. 站点接线：TranslateOptions（use_v3 / engine_tag）、Translator._ask_page_v3、
     translate_folder 的 v3 出图分支、缓存命中后仍走 v3 出图
  4. Web/CLI：/api/health 的 v3 字段、模型清单、pipeline CLI 参数

真模型跑通验证见 `python3 src/manga_v3.py test 图片.png`（需要先下载模型）。
"""

from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import manga_v3 as v3                     # noqa: E402
import manga18_translate as tr            # noqa: E402
import manga_pipeline as pipe             # noqa: E402


# --------------------------------------------------------------------------
# 假 ONNX 会话 / 假 SAM predictor
# --------------------------------------------------------------------------
class FakeDetSession:
    """RT-DETR：按整图坐标返回固定检测框（两次调用都返回同一批，用来测 NMS）。"""

    def __init__(self, dets):
        self.dets = dets          # [(cls, score, [x1,y1,x2,y2])]
        self.calls = 0

    def run(self, _outs, feeds):
        self.calls += 1
        size = feeds["orig_target_sizes"][0]
        w, h = int(size[0]), int(size[1])
        L = np.array([[d[0] for d in self.dets]], np.int64)
        S = np.array([[d[1] for d in self.dets]], np.float32)
        B = np.array([[d[2] for d in self.dets]], np.float32)
        # 分块检测时把框裁到块内（与真实模型行为一致）
        B[0, :, 1] = np.clip(B[0, :, 1], 0, h)
        B[0, :, 3] = np.clip(B[0, :, 3], 0, h)
        B[0, :, 0] = np.clip(B[0, :, 0], 0, w)
        B[0, :, 2] = np.clip(B[0, :, 2], 0, w)
        return [L, B, S]


class FakeDbSession:
    """manga_det DBNet：给定矩形区域输出概率图，其他位置为 0。"""

    def __init__(self, rect=None):
        self.rect = rect          # (x0,y0,x1,y1) in resized coords

    def run(self, _outs, feeds):
        x = feeds["x"]
        h, w = int(x.shape[2]), int(x.shape[3])
        o = np.zeros((1, 1, h, w), np.float32)
        if self.rect:
            x0, y0, x1, y1 = [int(v) for v in self.rect]
            o[0, 0, max(0, y0):min(h, y1), max(0, x0):min(w, x1)] = 1.0
        return [o]


class FakeLamaSession:
    """LaMa：把整块填充成固定灰度（用来验证 mask 区域被改写、区域外不动）。"""

    def __init__(self, value=127.0):
        self.value = value

    def run(self, _outs, feeds):
        img = feeds["image"]
        b, c, h, w = img.shape
        out = np.full((b, c, h, w), self.value / 255.0, np.float32)
        return [out]


class FakeSam:
    """SAM：把裁图里的深色像素当成字形 mask 返回。"""

    def __init__(self):
        self.image = None
        self.calls = 0

    def set_image(self, rgb):
        self.image = rgb

    def predict(self, box=None, multimask_output=True):
        self.calls += 1
        g = self.image.mean(axis=2)
        m = g < 128
        return np.stack([m, m, m]), np.array([0.9, 0.8, 0.7], np.float32), None


# --------------------------------------------------------------------------
# 1. 纯函数
# --------------------------------------------------------------------------
def test_valid_korean():
    assert v3.valid_korean("그만 좀 해라")
    assert not v3.valid_korean("hello world")
    assert not v3.valid_korean("가")              # 少于 2 音节
    assert not v3.valid_korean("abcdef가나")      # 拉丁占比过高


def test_lookup_sfx_exact_and_typo_tolerant():
    assert v3.lookup_sfx("와르르") == "哗啦啦"
    assert v3.lookup_sfx("와 르 르!") == "哗啦啦"   # 去空白/标点
    assert v3.lookup_sfx("채랑") == "哗啦"          # 单字容错（찰랑）
    assert v3.lookup_sfx("쿵") == "咚"
    assert v3.lookup_sfx("안녕하세요") is None


def test_clean_translation_filters():
    assert v3.clean_translation("翻译：你好") == "你好"
    assert v3.clean_translation("只输出译文：滚开") == "滚开"
    assert v3.clean_translation("Glossary: 경야=京雅") is None
    assert v3.clean_translation("京雅=京雅") is None          # 术语表复述
    assert v3.clean_translation("啊啊啊啊啊啊啊啊") is None   # 单字重复
    assert v3.clean_translation("你说你说你说你说") is None
    assert v3.clean_translation("x" * 201) is None
    # 气泡内短韩文对应超短译文会被过滤（保护「嗯」类幻觉）；text_free 不受限
    assert v3.clean_translation("嗯", ko="어", cls="bubble") is None
    assert v3.clean_translation("嗯", ko="어", cls="text_free") == "嗯"
    assert v3.clean_translation("...", ko="어디", cls="bubble") is None


def test_detect_tiled_nms_priority_and_low_filter():
    dets = [
        (0, 0.90, [10, 10, 150, 150]),      # bubble：内含 text_bubble → 应被丢弃
        (1, 0.85, [20, 20, 140, 140]),      # text_bubble：保留
        (2, 0.30, [200, 20, 380, 120]),     # 高置信 text_free：保留
        (2, 0.10, [30, 200, 180, 300]),     # 低置信 text_free：保留（待 VLM 复核）
        (2, 0.10, [30, 30, 120, 120]),      # 低置信且压在 text_bubble 上 → 丢弃
    ]
    img = np.full((300, 400, 3), 255, np.uint8)
    so = FakeDetSession(dets)
    out = v3.detect_tiled(so, img, tile=640, stride=512)
    assert so.calls >= 2                    # 整图 + 分块
    names = [d["cls_name"] for d in out]
    assert names.count("text_bubble") == 1
    assert names.count("bubble") == 0
    assert names.count("text_free") == 2
    lows = [d for d in out if d["low"]]
    assert len(lows) == 1 and lows[0]["box"] == [30, 200, 180, 300]
    # 按 (y, x) 排序
    assert out == sorted(out, key=lambda d: (d["box"][1], d["box"][0]))


def test_line_boxes_returns_scaled_boxes():
    so = FakeDbSession((8, 16, 48, 32))
    crop = np.full((64, 64, 3), 255, np.uint8)
    boxes = v3.line_boxes(so, crop)
    assert len(boxes) == 1
    x0, y0, x1, y1 = boxes[0]
    assert abs(x0 - 8) <= 1 and abs(y0 - 16) <= 1
    assert abs(x1 - 48) <= 1 and abs(y1 - 32) <= 1


def test_ink_and_stroke_mask_on_synthetic_page():
    img = np.full((200, 300, 3), 255, np.uint8)
    for y in range(60, 140, 12):            # 细横线模拟文字笔画（中值滤波保持白底）
        img[y:y + 4, 80:220] = 0
    big = np.dstack([img, img, img]).copy()
    big = np.repeat(np.repeat(img, 2, axis=0), 2, axis=1)
    m = v3._ink_mask(big, [70, 50, 230, 150], pad=10, k=21)
    assert m.dtype == np.uint8 and m.shape == big.shape[:2]
    assert m.sum() > 0
    # 只覆盖文字区域，气泡外大面积留白不应被选中
    assert m[:80, :].sum() == 0
    sm = v3._stroke_mask(img, [70, 50, 230, 150])
    assert sm.shape == (400, 600) and sm.sum() > 0


def test_text_free_mask_with_fake_sam():
    img = np.full((200, 200, 3), 255, np.uint8)
    for x in (90, 105, 120):                # 3 条细竖线模拟字形笔画
        img[85:145, x:x + 4] = 0
    sam = FakeSam()
    mso = FakeDbSession(None)
    m = v3._text_free_mask(img, [80, 80, 140, 150], 3, None, mso, sam)
    assert m is not None
    assert m.dtype == bool and m.shape == (200, 200)
    assert m.sum() > 0
    # 只圈字形附近（含白色描边生长），不会铺满整张图
    assert m.sum() < 0.2 * 200 * 200
    assert sam.calls >= 3                   # 词框 / 外扩 25% / 分格


def test_lama_cc_fills_mask_and_keeps_outside():
    base = np.full((96, 96, 3), 200, np.uint8)
    mask = np.zeros((96, 96), np.uint8)
    mask[40:56, 40:56] = 255
    out = v3._lama_cc(base, mask, FakeLamaSession(127.0))
    assert out.shape == base.shape and out.dtype == np.uint8
    # mask 内被改写（不再是 200）；mask 外保持原值
    assert out[48, 48].mean() != 200
    assert out[5, 5].mean() == 200


def test_smooth_fill_keeps_outside_pixels():
    orig = np.full((64, 64, 3), 180, np.uint8)
    filled = orig.copy()
    filled[20:40, 20:40] = 100
    mask = np.zeros((64, 64), np.uint8)
    mask[20:40, 20:40] = 255
    out = v3._smooth_fill(orig, filled, mask > 0)
    assert out.shape == orig.shape and out.dtype == np.uint8
    assert np.array_equal(out[0:5, 0:5], orig[0:5, 0:5])
    assert abs(int(out[30, 30].mean()) - 100) < 40


def test_typeset_draws_chinese_into_box():
    font = v3.find_font()
    if not font:
        pytest.skip("本机没有中文字体")
    eng = v3.V3Engine(v3.V3Options(font_path=font))
    clean = np.full((300, 400, 3), 255, np.uint8)
    items = [{"box": [20, 20, 180, 80], "cls": "bubble", "ko": "안녕", "zh": "你好世界"}]
    pil = eng.typeset_image(clean, items)
    arr = np.array(pil)
    assert arr.shape == (300, 400, 3)
    region = arr[40:160, 40:360]
    assert (region.min(axis=2) < 100).sum() > 50     # 框里确实画上了深色字


# --------------------------------------------------------------------------
# 2. V3Engine：模型状态与降级擦除
# --------------------------------------------------------------------------
def test_engine_status_reports_missing_models(tmp_path):
    eng = v3.V3Engine(v3.V3Options(model_dir=str(tmp_path)))
    st = eng.status()
    assert st["ok"] is False
    assert set(st["missing"]) == {"det", "md", "qota"}
    assert "download core" in st["detail"]
    with pytest.raises(v3.V3Error):
        eng.check()


def test_engine_status_ok_when_core_present(tmp_path):
    for mid in ("det", "md", "qota"):
        for rel, _url, min_sz in v3.MODEL_SPECS[mid]["files"]:
            p = tmp_path / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"\0" * min_sz)
    eng = v3.V3Engine(v3.V3Options(model_dir=str(tmp_path)))
    st = eng.status()
    assert st["ok"] is True
    assert st["features"]["det"] and st["features"]["md"] and st["features"]["qota"]
    assert not st["features"]["sam"] and not st["features"]["lama"]
    assert "SAM" not in eng.check()


def test_erase_image_fallback_without_sam_lama(tmp_path):
    """没有 SAM/LaMa 时走「墨迹 mask + TELEA」，不能抛错，且把原文擦掉。"""
    eng = v3.V3Engine(v3.V3Options(model_dir=str(tmp_path), use_sam=True, use_lama=True))
    img = np.full((200, 300, 3), 255, np.uint8)
    for y in range(60, 140, 12):
        img[y:y + 4, 80:220] = 0
    before = int((img.mean(axis=2) < 100).sum())
    items = [{"box": [70, 50, 230, 150], "cls": "bubble", "ko": "안녕", "zh": "你好"}]
    out = eng.erase_image(img, items)
    assert out.shape == (400, 600, 3)
    # 只看原文字所在区域（2x 坐标）
    region = out[100:300, 140:460]
    after = int((region.mean(axis=2) < 100).sum())
    assert after < before * 0.3
    # 框外保持原样（白）
    assert int(out[10, 10].mean()) == 255


def test_erase_skips_items_without_translation(tmp_path):
    eng = v3.V3Engine(v3.V3Options(model_dir=str(tmp_path)))
    img = np.full((80, 80, 3), 255, np.uint8)
    img[30:40, 30:50] = 0
    out = eng.erase_image(img, [{"box": [25, 25, 55, 45], "cls": "bubble",
                                 "ko": "뭐", "zh": ""}])
    assert int((out.mean(axis=2) < 100).sum()) > 0     # 没译文就不擦


def test_url_candidates_adds_mirror(monkeypatch):
    monkeypatch.delenv("MANGA_V3_MIRROR", raising=False)
    monkeypatch.delenv("HF_ENDPOINT", raising=False)
    monkeypatch.delenv("MANGA_MODEL_SOURCE", raising=False)
    cands = v3._url_candidates(
        "https://huggingface.co/ogkalu/ppocr-v6-onnx/resolve/main/manga_det_v0.2.onnx")
    # v3 原生 HF：HF 排第一、hf-mirror 第二，且三源都作为回退保留
    assert "huggingface.co" in cands[0]
    assert "hf-mirror.com" in cands[1]
    joined = " ".join(cands)
    assert "modelscope.cn" in joined and "modelscope.ai" in joined
    assert len(cands) == len(set(cands))  # 去重
    # 非 HF 地址（SAM 官方）原样返回，不加镜像
    assert v3._url_candidates("https://dl.fbaipublicfiles.com/x.pth") == [
        "https://dl.fbaipublicfiles.com/x.pth"]


def test_model_state_and_unknown_model(tmp_path):
    assert v3.model_state("det", str(tmp_path)) == {"ready": False, "bytes": 0}
    with pytest.raises(v3.V3Error):
        v3.ensure_model("nope", str(tmp_path))


# --------------------------------------------------------------------------
# 3. 站点接线：选项 / 缓存键 / 识别路径 / 出图分支
# --------------------------------------------------------------------------
def test_options_use_v3_and_engine_tag():
    o = tr.TranslateOptions(engine="v3")
    assert o.use_v3
    assert o.engine_tag.startswith("v3-")
    base = o.engine_tag
    assert tr.TranslateOptions(engine="v3.2").engine_tag == base   # 别名归一
    assert tr.TranslateOptions(engine="v3", v3_sam=False).engine_tag != base
    assert tr.TranslateOptions(engine="v3", v3_lama=False).engine_tag != base
    assert tr.TranslateOptions(engine="v3", v3_ft=False).engine_tag != base
    assert tr.TranslateOptions(engine="v3", v3_render="self").engine_tag != base
    assert tr.TranslateOptions(engine="v3", v3_translate="tri").engine_tag != base
    assert tr.TranslateOptions(engine="v3", render=tr.RenderOptions(translate_sfx=False)).engine_tag != base
    # 与其它引擎的缓存键不串
    assert not base.startswith("llm-")


class _FakeV3Engine:
    def __init__(self, items):
        self.items = items

    def read_page(self, path):
        return list(self.items)

    def translate_items(self, items, translate_fn, src="ko", translate_sfx=True, retry_fn=None):
        done, skipped = [], []
        for it in items:
            if it["cls"] == "text_free" and not translate_sfx:
                continue
            zh = translate_fn([it["ko"]], src)[0]
            done.append({"box": it["box"], "cls": it["cls"], "ko": it["ko"], "zh": zh,
                         "score": it.get("score", 0.0), "rect": it.get("rect"),
                         "rect3_used": it.get("rect3_used", False)})
        return done, skipped


class _FakeMt:
    def translate(self, texts, src="ko"):
        return [f"译:{t}" for t in texts]

    def flush(self):
        pass

    def summary(self):
        return "fake-mt"


def _make_translator(monkeypatch, items, render_marker=None):
    t = tr.Translator(None, tr.ApiConfig())
    monkeypatch.setattr(t, "_v3_engine", lambda opt: _FakeV3Engine(items))
    monkeypatch.setattr(t, "_v3_translator", lambda opt, backend: _FakeMt())
    if render_marker is not None:
        def fake_render(path, blocks, opt, dst):
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(render_marker)
            return dst
        monkeypatch.setattr(t, "_v3_render_page", fake_render)
    return t


def test_ask_page_v3_returns_blocks_and_maps_kind(monkeypatch, tmp_path):
    p = tmp_path / "001.png"
    p.write_bytes(b"fake")
    items = [
        {"box": [10, 10, 100, 50], "cls": "text_bubble", "score": 0.9,
         "ko": "안녕", "src": "qota"},
        {"box": [20, 100, 120, 180], "cls": "text_free", "score": 0.8,
         "ko": "와르르", "src": "manga-ft"},
    ]
    t = _make_translator(monkeypatch, items)
    lang, blocks, n = t._ask_page_v3(p, tr.TranslateOptions(engine="v3"))
    assert lang == "ko" and n == 1 and len(blocks) == 2
    assert blocks[0].kind == "bubble" and blocks[0].text == "안녕"
    assert blocks[1].kind == "stroke" and blocks[1].zh == "译:와르르"


def test_ask_page_v3_respects_no_sfx(monkeypatch, tmp_path):
    p = tmp_path / "001.png"
    p.write_bytes(b"fake")
    items = [{"box": [20, 100, 120, 180], "cls": "text_free", "score": 0.8,
              "ko": "와르르", "src": "manga-ft"}]
    t = _make_translator(monkeypatch, items)
    opt = tr.TranslateOptions(engine="v3",
                              render=tr.RenderOptions(translate_sfx=False))
    _lang, blocks, _n = t._ask_page_v3(p, opt)
    assert blocks == []


def test_translate_folder_uses_v3_render(monkeypatch, tmp_path):
    folder = tmp_path / "ch1"
    folder.mkdir()
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (100, 150), (255, 255, 255)).save(buf, format="PNG")
    (folder / "001.png").write_bytes(buf.getvalue())
    items = [{"box": [10, 10, 80, 40], "cls": "bubble", "score": 0.9,
              "ko": "안녕", "src": "qota"}]
    marker = b"V3-RENDERED-BYTES"
    t = _make_translator(monkeypatch, items, render_marker=marker)
    opt = tr.TranslateOptions(engine="v3", v3_render="v3")
    rep = t.translate_folder(folder, opt, fonts=None)
    assert rep.ok_pages == 1
    out = folder / tr.OUT_DIR_NAME / "001.png"
    assert out.is_file() and out.read_bytes() == marker

    # 缓存命中（第二次跑）也必须走 v3 出图，不能悄悄换回内置渲染
    out.unlink()
    t2 = _make_translator(monkeypatch, items, render_marker=marker)
    rep2 = t2.translate_folder(folder, opt, fonts=None)
    assert rep2.ok_pages == 1
    assert out.is_file() and out.read_bytes() == marker


def test_translate_folder_v3_render_self_uses_builtin(monkeypatch, tmp_path):
    if not tr.have_pillow() or not tr.find_cjk_font():
        pytest.skip("缺 Pillow 或中文字体")
    folder = tmp_path / "ch2"
    folder.mkdir()
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (200, 160), (255, 255, 255)).save(buf, format="PNG")
    (folder / "001.png").write_bytes(buf.getvalue())
    items = [{"box": [20, 20, 180, 120], "cls": "bubble", "score": 0.9,
              "ko": "안녕", "src": "qota"}]
    t = _make_translator(monkeypatch, items, render_marker=b"SHOULD-NOT-BE-USED")
    fonts = tr.FontBook(tr.find_cjk_font())
    opt = tr.TranslateOptions(engine="v3", v3_render="self")
    rep = t.translate_folder(folder, opt, fonts=fonts)
    assert rep.ok_pages == 1
    out = folder / tr.OUT_DIR_NAME / "001.png"
    assert out.is_file() and out.read_bytes() != b"SHOULD-NOT-BE-USED"
    assert out.stat().st_size > 100


# --------------------------------------------------------------------------
# 4. Web / CLI 接线
# --------------------------------------------------------------------------
def test_webapp_options_and_state(monkeypatch, tmp_path):
    import webapp
    monkeypatch.setenv("MANGA_V3_MODEL_DIR", str(tmp_path))

    class _Job:
        opts = {"engine": "v3", "v3_render": "self", "v3_sam": False,
                "v3_lama": True, "v3_ft": False, "v3_translate": "localmt",
                "tr_jobs": 2}

    o = webapp._make_options(_Job())
    assert o.engine == "v3" and o.v3_render == "self"
    assert o.v3_sam is False and o.v3_lama is True and o.v3_ft is False
    assert o.v3_translate == "localmt"

    st = webapp._v3_state()
    assert st["ok"] is False and set(st["missing"]) == {"det", "md", "qota"}
    assert st["model_dir"] == str(tmp_path)

    ids = [m["id"] for m in webapp.MODEL_CATALOG]
    for mid in ("v3_det", "v3_md", "v3_qota", "v3_ft", "v3_sam", "v3_lama", "v3_tri"):
        assert mid in ids
    assert webapp._model_state("v3_det") == {"ready": False, "bytes": 0}


def test_pipeline_cli_and_options():
    ap = pipe._build_parser()
    args = ap.parse_args(["run", "secret-class", "--engine", "v3",
                          "--v3-render", "self", "--v3-translate", "llm",
                          "--no-v3-sam", "--no-v3-lama", "--no-v3-ft",
                          "--v3-model-dir", "/tmp/m"])
    o = pipe._opt_from_args(args)
    assert o.engine == "v3" and o.v3_render == "self" and o.v3_translate == "llm"
    assert o.v3_sam is False and o.v3_lama is False and o.v3_ft is False
    assert o.v3_model_dir == "/tmp/m"
    # 默认值：三个增强都开、出图走 v3
    d = pipe._opt_from_args(ap.parse_args(["run", "x", "--engine", "v3"]))
    assert d.v3_render == "v3" and d.v3_sam and d.v3_lama and d.v3_ft
    assert d.v3_translate == "auto"


def test_translate_options_passthrough_in_pipeline():
    po = pipe.PipelineOptions(engine="v3", v3_render="self", v3_sam=False,
                              v3_translate="localmt", v3_model_dir="/data/v3")
    p = pipe.Pipeline(po)
    to = p.translate_options()
    assert to.engine == "v3" and to.use_v3
    assert to.v3_render == "self" and to.v3_sam is False
    assert to.v3_translate == "localmt" and to.v3_model_dir == "/data/v3"


def test_webui_exposes_v3_controls():
    html = (SRC / "webui.html").read_text(encoding="utf-8")
    assert 'value="v3"' in html
    for el in ("optV3Translate", "optV3Render", "optV3Sam", "optV3Lama", "optV3Ft",
               "v3Hint"):
        assert f'id="{el}"' in html, f"webui.html 缺 #{el}"
    assert "v3_translate:" in html and "v3_render:" in html


def test_render_page_keeps_source_size_and_long_webp(tmp_path):
    """成品默认缩回原图尺寸：长条页 2x 后超 WebP 16383 上限也不会保存失败。"""
    from PIL import Image
    import manga_v3

    src = tmp_path / "long.webp"
    Image.new("RGB", (64, 9000), "white").save(src, quality=90)
    eng = manga_v3.V3Engine(manga_v3.V3Options(
        use_sam=False, use_lama=False, use_ft=False), log=lambda m: None)
    dst = tmp_path / "out.webp"
    eng.render_page(src, [], dst)
    assert Image.open(dst).size == (64, 9000)

    # out_2x 打开时保留 2x 精度（短页可正常存 webp）
    src2 = tmp_path / "short.webp"
    Image.new("RGB", (40, 30), "white").save(src2)
    eng2 = manga_v3.V3Engine(manga_v3.V3Options(
        use_sam=False, use_lama=False, use_ft=False, out_2x=True),
        log=lambda m: None)
    dst2 = tmp_path / "out2.webp"
    eng2.render_page(src2, [], dst2)
    assert Image.open(dst2).size == (80, 60)


def test_ask_page_v3_falls_back_on_non_korean_page(monkeypatch, tmp_path):
    """v3 的 OCR 只认韩文：整页没谚文时自动交给常规多语种引擎。"""
    p = tmp_path / "001.png"
    p.write_bytes(b"fake")
    items = [{"box": [10, 10, 200, 50], "cls": "text_bubble", "score": 0.9,
              "ko": "I BECAME AN ORPHAN", "src": "qota"}]
    t = _make_translator(monkeypatch, items)
    hit = {}

    def fake_fallback(path, opt):
        hit["called"] = path.name
        return "en", [], 1

    monkeypatch.setattr(t, "_ask_page_fallback", fake_fallback)
    lang, blocks, _n = t._ask_page_v3(p, tr.TranslateOptions(engine="v3"))
    assert hit.get("called") == "001.png" and lang == "en" and blocks == []


def test_mt_engine_resolves_v3_translate_backend(monkeypatch):
    """engine=v3 的常规兜底路径也要按 v3_translate 选翻译后端，而不是免费链。"""
    t = tr.Translator(None, tr.ApiConfig())
    seen = {}
    monkeypatch.setattr(t, "_v3_translate_backend",
                        lambda opt: seen.setdefault("called", True) and "free")
    mt = t._mt_engine(tr.TranslateOptions(engine="v3"))
    assert seen.get("called") and hasattr(mt, "translate")


def test_ask_page_v3_falls_back_when_korean_ratio_too_low(monkeypatch, tmp_path):
    """英文正文 + 零星韩文拟声词（本站常见源图）：整页交给常规引擎。"""
    p = tmp_path / "002.webp"
    p.write_bytes(b"fake")
    items = [{"box": [10, i * 40, 200, i * 40 + 30], "cls": "text_bubble",
              "score": 0.9, "ko": "HELLO THERE FRIEND", "src": "qota"}
             for i in range(4)]
    items.append({"box": [10, 300, 120, 340], "cls": "text_free", "score": 0.9,
                  "ko": "달그락 달그락", "src": "qota"})
    t = _make_translator(monkeypatch, items)
    hit = {}
    monkeypatch.setattr(t, "_ask_page_fallback",
                        lambda path, opt: hit.setdefault("x", 1) and ("en", [], 1))
    lang, _blocks, _n = t._ask_page_v3(p, tr.TranslateOptions(engine="v3"))
    assert hit.get("x") == 1 and lang == "en"


def test_tri_model_spec_includes_chat_template():
    """Tri 仓库把模板单独放 chat_template.jinja，下载清单必须带上它。"""
    files = [f[0] for f in v3.MODEL_SPECS["tri"]["files"]]
    assert any(f.endswith("chat_template.jinja") for f in files)
    assert any(f.endswith("model-00001-of-00002.safetensors") for f in files)


def test_tri_translator_reports_missing_model(tmp_path):
    """没下 Tri 时给出可操作的提示，而不是让 transformers 抛底层异常。"""
    t = v3.TriTranslator(str(tmp_path / "tri18b"))
    with pytest.raises(v3.V3Error) as ei:
        t.translate(["안녕"])
    assert "未下载" in str(ei.value) and "download tri" in str(ei.value)


def test_from_pretrained_compat_old_and_new_transformers(monkeypatch):
    """4.46 只认 torch_dtype，5.x 只认 dtype，按版本选对参数。"""
    calls = []

    class OldLoader:
        @classmethod
        def from_pretrained(cls, path, **kw):
            calls.append(("old", kw))
            assert "torch_dtype" in kw and "dtype" not in kw
            return "old-model"

    class NewLoader:
        @classmethod
        def from_pretrained(cls, path, **kw):
            calls.append(("new", kw))
            if "torch_dtype" in kw and "dtype" not in kw:
                raise TypeError("LlamaForCausalLM.__init__() got an unexpected keyword argument 'torch_dtype'")
            assert "dtype" in kw
            return "new-model"

    sentinel = object()
    monkeypatch.setattr(v3, "_transformers_version", lambda: (4, 46, 3))
    assert v3._from_pretrained_compat(OldLoader, "m", dtype=sentinel, foo=1) == "old-model"
    assert calls[0][1]["torch_dtype"] is sentinel

    calls.clear()
    monkeypatch.setattr(v3, "_transformers_version", lambda: (5, 26, 0))
    assert v3._from_pretrained_compat(NewLoader, "m", dtype=sentinel) == "new-model"
    assert len(calls) == 1 and calls[0][1]["dtype"] is sentinel

    # 版本探测失灵时仍可兜底换关键字
    monkeypatch.setattr(v3, "_transformers_version", lambda: (0, 0, 0))
    assert v3._from_pretrained_compat(NewLoader, "m", dtype=sentinel) == "new-model"


def test_manga_ft_uses_native_paddleocr_vl_not_remote_py(monkeypatch):
    """微调仓库不带自定义 .py：旧版要给人话提示，新版走原生类不找远程文件。"""
    src = (SRC / "manga_v3.py").read_text(encoding="utf-8")
    assert "trust_remote_code=True)" not in src
    assert "_check_manga_ft_runtime()" in src
    assert "AutoModelForCausalLM.from_pretrained(" not in src
    assert "_from_pretrained_compat(" in src

    monkeypatch.setattr(v3, "_transformers_version", lambda: (4, 46, 3))
    with pytest.raises(RuntimeError) as ei:
        v3._check_manga_ft_runtime()
    assert "5.26" in str(ei.value) and "configuration_paddleocr_vl.py" in str(ei.value)
    monkeypatch.setattr(v3, "_transformers_version", lambda: (5, 26, 0))
    v3._check_manga_ft_runtime()


def test_docker_runtime_matches_manga_ft_requirements():
    """部署镜像版本必须满足 Manga-ft 原生 PaddleOCR-VL（torch2.6/transformers5.26/jinja2）。"""
    req = (ROOT / "deploy" / "requirements-all.txt").read_text(encoding="utf-8")
    assert "transformers==5.26.0" in req
    assert "torch==2.6.0" in req and "torchvision==0.21.0" in req
    assert "jinja2>=3.1.6" in req
    assert "4.46.3" not in req
    for name in ("Dockerfile", "deploy/Dockerfile", "deploy/Dockerfile.gpu"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert "pytorch/pytorch:2.6.0-cuda12.4-cudnn9-runtime" in text, name


def test_manga_ft_requires_new_enough_jinja2(monkeypatch):
    """transformers 5.26 的 apply_chat_template 需要 jinja2>=3.1.6，过旧时给明确提示。"""
    monkeypatch.setattr(v3, "_transformers_version", lambda: (5, 26, 0))
    monkeypatch.setattr(v3, "_jinja2_version", lambda: (3, 1, 5))
    with pytest.raises(RuntimeError) as ei:
        v3._check_manga_ft_runtime()
    assert "jinja2" in str(ei.value) and "3.1.6" in str(ei.value)
    monkeypatch.setattr(v3, "_jinja2_version", lambda: (3, 1, 6))
    v3._check_manga_ft_runtime()
    monkeypatch.setattr(v3, "_jinja2_version", lambda: ())
    v3._check_manga_ft_runtime()


def test_v3_auto_backend_skips_dead_local_llm(monkeypatch, tmp_path):
    """线上配置了本机 Ollama 但没启动：auto 要回落 NLLB/免费链，不能每页报错。"""
    import manga_llm
    import manga18_local_translate as lt

    cfg = manga_llm.load_config({"provider": "ollama"})
    assert cfg.is_local
    monkeypatch.setattr(manga_llm, "load_config", lambda *a, **kw: cfg)
    monkeypatch.setattr(lt, "have_engine", lambda: True)
    logs = []
    t = tr.Translator(None, tr.ApiConfig(), log=logs.append)
    monkeypatch.setattr(t, "_local_llm_reachable", lambda base, timeout=1.2: False)
    # 用空的隔离目录，避免本机残留的 tri18b/config.json 影响回落判定
    opt = tr.TranslateOptions(engine="v3", v3_translate="auto",
                              v3_model_dir=str(tmp_path))
    assert t._v3_translate_backend(opt) == "localmt"
    # 结果缓存：后续页面不再探测、不再重复日志
    assert any("未监听" in x for x in logs)
    assert t._v3_translate_backend(opt) == "localmt"
    assert sum("未监听" in x for x in logs) == 1

    # 显式 llm 保持严格选择，不偷偷换后端
    assert t._v3_translate_backend(tr.TranslateOptions(engine="v3", v3_translate="llm")) == "llm"


def test_v3_auto_backend_uses_local_llm_when_alive(monkeypatch):
    import manga_llm
    cfg = manga_llm.load_config({"provider": "ollama"})
    monkeypatch.setattr(manga_llm, "load_config", lambda *a, **kw: cfg)
    t = tr.Translator(None, tr.ApiConfig())
    monkeypatch.setattr(t, "_local_llm_reachable", lambda base, timeout=1.2: True)
    assert t._v3_translate_backend(tr.TranslateOptions(engine="v3")) == "llm"


def test_translate_folder_finalizes_tri_backend(monkeypatch, tmp_path):
    """Tri 后端也要支持 translate_folder 收尾，回退常规引擎后不能整章崩溃。"""
    from PIL import Image

    folder = tmp_path / "ch-tri"
    folder.mkdir()
    Image.new("RGB", (100, 150), "white").save(folder / "001.png")
    items = [{"box": [10, 10, 80, 40], "cls": "bubble", "score": 0.9,
              "ko": "안녕", "src": "qota"}]
    t = _make_translator(monkeypatch, items, render_marker=b"V3-RENDERED")
    t._mt = v3.TriTranslator(str(tmp_path / "tri18b"))

    rep = t.translate_folder(folder, tr.TranslateOptions(engine="v3"), fonts=None)

    assert rep.ok_pages == 1
    assert t._mt.flush() is None
    assert t._mt.summary() == ""       # 本测试不加载真模型
    t._mt._model = object()
    assert "Tri-1.8B" in t._mt.summary()


# --------------------------------------------------------------------------
# 5. 与参考流水线对齐：Tri 优先/缓存、rect 透传、简化 prompt 重试
# --------------------------------------------------------------------------
def test_v3_auto_backend_prefers_tri_when_model_present(monkeypatch, tmp_path):
    """线上有 Tri 模型时 auto 必须优先 Tri-1.8B，而不是静默换成 NLLB。"""
    import types
    import manga_llm
    import manga18_local_translate as lt
    (tmp_path / "tri18b").mkdir()
    (tmp_path / "tri18b" / "config.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(manga_llm, "load_config",
                        lambda *a, **kw: types.SimpleNamespace(
                            base="", model="", key="", is_local=False))
    monkeypatch.setattr(lt, "have_engine", lambda: True)
    t = tr.Translator(None, tr.ApiConfig())
    opt = tr.TranslateOptions(engine="v3", v3_translate="auto", v3_model_dir=str(tmp_path))
    assert t._v3_translate_backend(opt) == "tri"


def test_v3_tri_translator_is_cached_across_pages(monkeypatch, tmp_path):
    """Tri 模型只构造/加载一次：跨页并发不能每页各建一个（会反复加载 7GB）。"""
    import manga_v3
    (tmp_path / "tri18b").mkdir()
    (tmp_path / "tri18b" / "config.json").write_text("{}", encoding="utf-8")
    created = []

    class FakeTri:
        def __init__(self, model_dir="", glossary="", log=None):
            self.dir = __import__("pathlib").Path(model_dir or (tmp_path / "tri18b"))
            created.append(self)

        def translate(self, texts, src="ko"):
            return list(texts)

    monkeypatch.setattr(manga_v3, "TriTranslator", FakeTri)
    t = tr.Translator(None, tr.ApiConfig())
    opt = tr.TranslateOptions(engine="v3", v3_translate="tri", v3_model_dir=str(tmp_path))
    a = t._v3_translator(opt, "tri")
    b = t._v3_translator(opt, "tri")
    assert a is b and len(created) == 1
    assert t._mt is a


def test_v3_block_carries_rect_metadata_to_erase(monkeypatch, tmp_path):
    """rect / rect3_used / score 要穿过 Block 与缓存，擦除才能按参考方案扩大搜索窗。"""
    p = tmp_path / "001.png"
    p.write_bytes(b"fake")
    items = [{"box": [20, 100, 120, 180], "cls": "text_free", "score": 0.12,
              "ko": "와르르", "src": "manga-ft",
              "rect": [0, 80, 160, 210], "rect3_used": True}]
    t = _make_translator(monkeypatch, items)
    _lang, blocks, _n = t._ask_page_v3(p, tr.TranslateOptions(engine="v3"))
    assert blocks[0].rect == (0, 80, 160, 210)
    assert blocks[0].rect3_used is True and blocks[0].score == 0.12
    # 缓存往返（1000 归一化）后仍能还原
    obj = {"lang": "ko", "blocks": [b.as_dict(200, 300) for b in blocks]}
    _lang2, got = tr.blocks_from_obj(obj, 200, 300)
    assert got[0].rect == (0, 80, 160, 210) and got[0].rect3_used is True
    # 渲染桥接必须把 rect 继续传给 V3Engine.render_page
    captured = {}

    class _Eng:
        def render_page(self, path, items, dst):
            captured["items"] = list(items)
            dst.write_bytes(b"x")
            return dst

    monkeypatch.setattr(t, "_v3_engine", lambda opt: _Eng())
    t._v3_render_page(p, blocks, tr.TranslateOptions(engine="v3"), tmp_path / "out.png")
    assert captured["items"][0]["rect"] == [0, 80, 160, 210]
    assert captured["items"][0]["rect3_used"] is True


def test_translate_items_uses_simple_retry_when_filtered():
    """首次译文被指令污染时，重试要走简化 prompt 入口（参考方案 stage4）。"""
    eng = v3.V3Engine(v3.V3Options())
    items = [{"box": [0, 0, 100, 40], "cls": "bubble", "score": 0.9,
              "ko": "안녕하세요 반갑습니다"}]
    calls = []

    def bad(texts, src="ko"):
        calls.append(("main", list(texts)))
        return ["简体中文翻译结果，请勿解释。"]

    def simple(texts, src="ko"):
        calls.append(("simple", list(texts)))
        return ["你好，很高兴见到你！"]

    done, skipped = eng.translate_items(items, bad, retry_fn=simple)
    assert len(done) == 1 and done[0]["zh"] == "你好，很高兴见到你！"
    assert [c[0] for c in calls] == ["main", "simple"] and not skipped


def test_ask_page_v3_korean_gate_counts_boxes_not_lines(monkeypatch, tmp_path):
    """韩文占比要按检测框合并后统计：1 音节短行不能把整页误踢回常规引擎。"""
    p = tmp_path / "001.png"
    p.write_bytes(b"fake")
    items = []
    pairs = [("응", "왜"), ("뭐", "해"), ("좋", "아"), ("가", "자")]
    for i, (a, b) in enumerate(pairs):
        box = [10, 10 + i * 60, 100, 50 + i * 60]
        items.append({"box": box, "cls": "bubble", "score": 0.9, "ko": a, "src": "qota"})
        items.append({"box": box, "cls": "bubble", "score": 0.9, "ko": b, "src": "qota"})
    t = _make_translator(monkeypatch, items)
    called = {}
    monkeypatch.setattr(t, "_ask_page_fallback",
                        lambda path, opt: called.setdefault("fb", True) and ("en", [], 1))
    _lang, blocks, _n = t._ask_page_v3(p, tr.TranslateOptions(engine="v3"))
    assert not called, "正常韩文页不应被踢回常规引擎"
    assert len(blocks) >= 4


def test_tri_prompt_keeps_fixed_glossary_prefix_before_custom(tmp_path):
    """新方案：固定术语表行必须前置，自定义术语只能追加，不能被替换掉。"""
    t = v3.TriTranslator(str(tmp_path / "tri18b"), glossary="Alice=爱丽丝")
    assert t.glossary.startswith(v3.TriTranslator.GLOSS)
    assert "Alice=爱丽丝" in t.glossary
    t2 = v3.TriTranslator(str(tmp_path / "tri18b"), glossary="")
    assert t2.glossary == v3.TriTranslator.GLOSS
    # 26 条拟声词词典（与 v3.2 文档一致）
    assert len(v3.SFX) == 26 and v3.SFX["찰랑"] == "哗啦" and v3.SFX["경악"] == "惊愕"
