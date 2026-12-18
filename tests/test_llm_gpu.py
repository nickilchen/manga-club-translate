# -*- coding: utf-8 -*-
"""大模型引擎与 GPU 探测的离线测试。

不起真模型、不连外网：本地起一个假的 OpenAI 兼容服务（/v1/chat/completions），
把「请求格式、重试、序号对齐、术语表注入」这些真正容易写错的地方跑一遍。
"""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import manga18_translate as tr  # noqa: E402
import manga_gpu  # noqa: E402
import manga_llm  # noqa: E402


# --------------------------------------------------------------------------
# 假 OpenAI 服务
# --------------------------------------------------------------------------
class _State:
    def __init__(self) -> None:
        self.calls = 0
        self.fail_next = 0
        self.last_body: dict = {}
        self.require_key = ""


STATE = _State()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # 安静
        pass

    def _json(self, code: int, obj: dict) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path.endswith("/models"):
            self._json(200, {"data": [{"id": "fake-model"}, {"id": "fake-model-mini"}]})
        else:
            self._json(404, {"error": {"message": "not found"}})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        STATE.calls += 1
        STATE.last_body = body

        if STATE.require_key:
            got = (self.headers.get("Authorization") or "").replace("Bearer ", "")
            if got != STATE.require_key:
                self._json(401, {"error": {"message": "invalid api key"}})
                return
        if STATE.fail_next > 0:
            STATE.fail_next -= 1
            self._json(429, {"error": {"message": "rate limited"}})
            return

        user = ""
        for m in body.get("messages") or []:
            if m.get("role") == "user":
                user = str(m.get("content") or "")
        lines = []
        for line in user.splitlines():
            line = line.strip()
            if line and line[0].isdigit() and ". " in line:
                no, text = line.split(". ", 1)
                try:
                    lines.append((int(no), text))
                except ValueError:
                    pass
        if not lines:
            # 探活请求没有编号行，回一句人话（真实模型也是这样）
            content = "可用"
        else:
            content = json.dumps({"zh": [{"i": i, "t": "译:" + t} for i, t in lines]},
                                 ensure_ascii=False)
        self._json(200, {
            "id": "fake", "object": "chat.completion",
            "choices": [{"index": 0, "message": {
                "role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
        })


@pytest.fixture(scope="module")
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/v1"
    srv.shutdown()


def _cfg(base: str, **kw) -> manga_llm.LLMConfig:
    cfg = manga_llm.load_config({"base": base, "model": "fake-model", "key": "k"}, provider="custom")
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


# --------------------------------------------------------------------------
# 配置与预设
# --------------------------------------------------------------------------
def test_presets_and_config():
    cfg = manga_llm.load_config({"provider": "deepseek", "key": "sk-1"})
    assert cfg.base == "https://api.deepseek.com/v1"
    assert cfg.model == "deepseek-chat"
    assert cfg.endpoint.endswith("/chat/completions")
    assert cfg.models_endpoint.endswith("/models")
    assert "sk-1" not in json.dumps(cfg.masked(), ensure_ascii=False)
    assert manga_llm.load_config({"provider": "ollama"}).is_local
    assert not manga_llm.load_config({"provider": "deepseek"}).is_local


def test_glossary_parse():
    g = manga_llm.parse_glossary("Alice=爱丽丝\nBob -> 鲍勃\n# 注释\nCarol：卡罗尔\n坏行\n")
    assert list(g.items()) == [("Alice", "爱丽丝"), ("Bob", "鲍勃"), ("Carol", "卡罗尔")]


# --------------------------------------------------------------------------
# 客户端
# --------------------------------------------------------------------------
def test_probe_and_models(server):
    client = manga_llm.LLMClient(_cfg(server))
    info = client.probe()
    assert info["ok"] is True
    assert info["reply"] == "可用"
    assert "fake-model-mini" in info["models"]


def test_retry_on_429(server):
    STATE.fail_next = 1
    before = STATE.calls
    client = manga_llm.LLMClient(_cfg(server, retries=3))
    out = client.chat([{"role": "user", "content": "1. hello"}])
    assert "译:hello" in out
    assert STATE.calls - before >= 2, "429 后应当重试"


def test_401_is_not_retried(server):
    STATE.require_key = "right-key"
    try:
        client = manga_llm.LLMClient(_cfg(server, key="wrong-key", retries=3))
        before = STATE.calls
        with pytest.raises(manga_llm.LLMError) as e:
            client.chat([{"role": "user", "content": "hi"}])
        assert "API Key" in str(e.value)
        assert STATE.calls - before == 1, "配置错误不该重试"
    finally:
        STATE.require_key = ""


# --------------------------------------------------------------------------
# 翻译器
# --------------------------------------------------------------------------
def test_translate_batches_and_order(server):
    t = manga_llm.LLMTranslator(_cfg(server, batch=2))
    texts = ["Hello", "Bye", "Thanks", "Ok", "Sure"]
    got = t.translate(texts, "en")
    assert got == ["译:Hello", "译:Bye", "译:Thanks", "译:Ok", "译:Sure"]
    assert t.stats.batches == 3          # 5 条 / 每批 2 条
    assert t.stats.failed == 0


def test_translate_dedup_and_chinese(server):
    t = manga_llm.LLMTranslator(_cfg(server, batch=10))
    got = t.translate(["Hi", "Hi", "这是中文", ""], "en")
    assert got[0] == got[1] == "译:Hi"
    assert got[2] == "这是中文"
    assert got[3] == ""
    assert t.stats.lines == 1, "重复文本只该送一次"


def test_glossary_injected(server):
    t = manga_llm.LLMTranslator(_cfg(server, batch=10), glossary="Alice=爱丽丝")
    t.translate(["Alice is here"], "en")
    sent = json.dumps(STATE.last_body, ensure_ascii=False)
    assert "Alice = 爱丽丝" in sent


def test_length_mismatch_falls_back(server, monkeypatch):
    """模型少回一条时，不能整体错位：缺的那条单独补，补不上就空串。"""
    t = manga_llm.LLMTranslator(_cfg(server, batch=10))
    calls = {"n": 0}

    def fake_chat_json(system, user, max_tokens=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"zh": [{"i": 1, "t": "甲"}]}      # 只回第 1 条
        return {"zh": [{"i": 1, "t": "乙"}]}          # 补第 2 条

    monkeypatch.setattr(t.client, "chat_json", fake_chat_json)
    got = t.translate(["one", "two"], "en")
    assert got == ["甲", "乙"]


def test_engine_tag_differs_by_model():
    a = tr.TranslateOptions(engine="llm", llm_model="m1")
    b = tr.TranslateOptions(engine="llm", llm_model="m2")
    c = tr.TranslateOptions(engine="llm", llm_model="m1", llm_glossary="A=阿")
    assert a.engine_tag != b.engine_tag
    assert a.engine_tag != c.engine_tag
    assert a.engine_tag.startswith("llm-")
    assert a.use_llm and a.recognized_engine


def test_llm_engine_wired_into_pipeline():
    import manga_pipeline as pipe
    o = pipe.PipelineOptions(engine="llm", llm_provider="deepseek", llm_key="sk-x",
                             llm_model="deepseek-chat")
    t = pipe.Pipeline(o).translate_options()
    assert t.engine == "llm"
    assert t.llm_provider == "deepseek"
    assert t.llm_model == "deepseek-chat"


# --------------------------------------------------------------------------
# GPU
# --------------------------------------------------------------------------
def test_gpu_detect_contract():
    i = manga_gpu.detect(refresh=True)
    assert i.backend in ("cuda", "mps", "cpu")
    assert isinstance(i.active, bool)
    assert isinstance(i.as_dict(), dict)
    assert manga_gpu.describe()
    provs = manga_gpu.onnx_providers()
    last = provs[-1] if isinstance(provs[-1], str) else provs[-1][0]
    assert last == "CPUExecutionProvider", "CPU 必须兜底"
    assert manga_gpu.torch_device() in ("cpu", "mps") or \
        manga_gpu.torch_device().startswith("cuda")


def test_gpu_forced_cpu(monkeypatch):
    monkeypatch.setenv("MANGA_DEVICE", "cpu")
    manga_gpu.reset_cache()
    try:
        i = manga_gpu.detect(refresh=True)
        assert i.forced_cpu is True
        assert i.active is False
        assert manga_gpu.onnx_providers() == ["CPUExecutionProvider"]
        assert manga_gpu.torch_device() == "cpu"
    finally:
        manga_gpu.reset_cache()


def test_env_base_overrides_preset(monkeypatch):
    """环境变量 MANGA_LLM_BASE 必须能覆盖 provider 预设地址（Docker ollama 场景）。"""
    monkeypatch.setenv("MANGA_LLM_PROVIDER", "ollama")
    monkeypatch.setenv("MANGA_LLM_BASE", "http://ollama:11434/v1")
    cfg = manga_llm.load_config({}, provider="ollama")
    assert cfg.base == "http://ollama:11434/v1"
    assert cfg.model == "qwen2.5:7b"


def test_system_presets_only_override_active(monkeypatch):
    """/api/system 的 presets 只把当前生效 provider 换成 env 地址，其余保持预设。"""
    import webapp
    monkeypatch.setenv("MANGA_LLM_PROVIDER", "ollama")
    monkeypatch.setenv("MANGA_LLM_BASE", "http://ollama:11434/v1")
    presets = {p["key"]: p for p in webapp.api_system()["presets"]}
    assert presets["ollama"]["base"] == "http://ollama:11434/v1"
    # deepseek 不该被全局 env 带偏
    assert presets["deepseek"]["base"] == "https://api.deepseek.com/v1"
