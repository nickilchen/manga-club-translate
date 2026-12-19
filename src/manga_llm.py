#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""大模型翻译引擎：把 OCR 出来的气泡文本整页丢给 LLM，一次翻完。

为什么单独一个模块，而不是塞进 `manga18_translate.py`：

1. **接口要能换**。`manga18_translate._mt_engine` 只认一个契约
   `translate(texts, src) -> list[str]`，NLLB、免费接口链、大模型三条路都实现它，
   上层（识别/抹字/嵌字/缓存）一个字不用改。
2. **整页上下文是质量的来源**。逐条翻（NLLB 那样）会把「그 녀석」翻成「那家伙」，
   而整页一起看才知道那是谁。所以这里按页批量、带术语表、带前文参考。
3. **要能对接本地模型**。vLLM / Ollama / LM Studio 都是 OpenAI 兼容接口，
   换个 base 就能跑，不用改代码 —— 这也是「GPU 支持」最实用的一环：
   7B 量化模型在 4090 上能到 60+ token/s，比在线 API 还快，且不花钱。

支持的服务商都是 OpenAI 兼容的 `/chat/completions`：

    openai      api.openai.com            gpt-4o-mini
    deepseek    api.deepseek.com          deepseek-chat          ← 便宜、中文好
    qwen        dashscope.aliyuncs.com    qwen-plus / qwen-vl-max
    zhipu       open.bigmodel.cn          glm-4-plus
    moonshot    api.moonshot.cn           moonshot-v1-8k
    siliconflow api.siliconflow.cn        Qwen/Qwen2.5-72B-Instruct
    openrouter  openrouter.ai/api/v1      任意模型
    ollama      127.0.0.1:11434/v1        qwen2.5:7b             ← 本机 GPU
    vllm        127.0.0.1:8000/v1         Qwen/Qwen2.5-7B-Instruct ← 本机 GPU
    lmstudio    127.0.0.1:1234/v1         本机加载的模型

用法（库）：

    cfg = manga_llm.load_config({"provider": "deepseek", "key": "sk-..."})
    tr = manga_llm.LLMTranslator(cfg, log=print, glossary="Alice=爱丽丝")
    tr.translate(["Hello there.", "See you tomorrow."], src="en")

用法（命令行自检，不联网）：

    python manga_llm.py            # 预设表 + 解析/批处理逻辑自检
    python manga_llm.py --probe    # 用当前配置真连一次（需要 Key）
"""

from __future__ import annotations

import json
import os
import random
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict, deque
from dataclasses import dataclass
from typing import Any, Callable, Deque, Dict, List, Optional, Sequence, Tuple

__all__ = [
    "LLMError", "Provider", "PROVIDERS", "LLMConfig", "load_config",
    "describe_providers", "LLMClient", "LLMTranslator", "parse_glossary",
]

DEFAULT_TIMEOUT = 90.0
DEFAULT_BATCH = 24              # 一次请求最多几条气泡
DEFAULT_CHAR_BUDGET = 3200      # 一次请求最多多少字符（长条漫一页可能 60 条）
MAX_RETRIES = 3


# --------------------------------------------------------------------------
# 服务商预设
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Provider:
    key: str
    label: str
    base: str
    model: str
    vision: bool = False        # 能不能看图（vision 引擎只列这些）
    local: bool = False         # 本机服务，不校验 Key
    note: str = ""
    keys_url: str = ""


PROVIDERS: Dict[str, Provider] = {
    p.key: p for p in (
        Provider("openai", "OpenAI", "https://api.openai.com/v1", "gpt-4o-mini",
                 vision=True, note="官方接口，国内需代理", keys_url="https://platform.openai.com/api-keys"),
        Provider("deepseek", "DeepSeek", "https://api.deepseek.com/v1", "deepseek-chat",
                 note="性价比最高，中文表达自然", keys_url="https://platform.deepseek.com/api_keys"),
        Provider("qwen", "通义千问（阿里云）", "https://dashscope.aliyuncs.com/compatible-mode/v1",
                 "qwen-plus", vision=True, note="qwen-vl-max 可看图",
                 keys_url="https://bailian.console.aliyun.com/"),
        Provider("zhipu", "智谱 GLM", "https://open.bigmodel.cn/api/paas/v4", "glm-4-plus",
                 vision=True, note="glm-4v-plus 可看图", keys_url="https://open.bigmodel.cn/usercenter/apikeys"),
        Provider("moonshot", "月之暗面 Kimi", "https://api.moonshot.cn/v1", "moonshot-v1-8k",
                 note="长上下文，适合长条漫", keys_url="https://platform.moonshot.cn/console/api-keys"),
        Provider("siliconflow", "硅基流动", "https://api.siliconflow.cn/v1",
                 "Qwen/Qwen2.5-72B-Instruct", vision=True,
                 note="聚合多家开源模型，有免费额度", keys_url="https://cloud.siliconflow.cn/account/ak"),
        Provider("openrouter", "OpenRouter", "https://openrouter.ai/api/v1",
                 "qwen/qwen-2.5-72b-instruct", vision=True,
                 note="一个 Key 调所有模型", keys_url="https://openrouter.ai/keys"),
        Provider("gemini", "Google Gemini", "https://generativelanguage.googleapis.com/v1beta/openai",
                 "gemini-2.0-flash", vision=True, note="OpenAI 兼容层", keys_url="https://aistudio.google.com/apikey"),
        Provider("ollama", "Ollama（本机）", "http://127.0.0.1:11434/v1", "qwen2.5:7b",
                 vision=True, local=True, note="本机 GPU 推理，不联网、不花钱"),
        Provider("qwenputer", "Qwenputer（本机）", "http://127.0.0.1:11435/v1", "qwenputer-fs",
                 local=True, note="Qwen3.5-4B 实验模型（deploy/llm_server.py，CPU 较慢）"),
        Provider("vllm", "vLLM（本机/内网）", "http://127.0.0.1:8000/v1",
                 "Qwen/Qwen2.5-7B-Instruct", local=True, note="吞吐最高，适合批量汉化"),
        Provider("lmstudio", "LM Studio（本机）", "http://127.0.0.1:1234/v1", "local-model",
                 local=True, note="图形界面加载模型，开服务即用"),
        Provider("custom", "自定义（OpenAI 兼容）", "", "", vision=True,
                 note="任何兼容 /chat/completions 的服务"),
    )
}


def describe_providers(vision_only: bool = False) -> str:
    lines = ["可用的大模型服务商（--llm-provider）："]
    for p in PROVIDERS.values():
        if vision_only and not p.vision:
            continue
        if p.key == "custom":
            continue
        tag = " [本机]" if p.local else ""
        lines.append(f"  {p.key:<12}{p.label}{tag:<6}  {p.model:<30}{p.base}")
    lines.append("")
    lines.append("也可以直接给 --llm-base / --llm-model，任何 OpenAI 兼容接口都行。")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------
@dataclass
class LLMConfig:
    provider: str = ""
    base: str = ""
    key: str = ""
    model: str = ""
    temperature: float = 0.3
    max_tokens: int = 4096
    timeout: float = DEFAULT_TIMEOUT
    retries: int = MAX_RETRIES
    proxy: str = ""
    json_mode: bool = True          # 服务端不认 response_format 会自动降级重试
    batch: int = DEFAULT_BATCH
    char_budget: int = DEFAULT_CHAR_BUDGET
    concurrency: int = 4            # 同时最多几个请求（防限流）
    glossary: str = ""              # "Alice=爱丽丝" 每行一条，或文件路径
    context_lines: int = 8          # 带多少条前文译文做参考
    target: str = "简体中文"

    @property
    def endpoint(self) -> str:
        base = (self.base or "").rstrip("/")
        if not base:
            return ""
        if base.endswith("/chat/completions"):
            return base
        return base + "/chat/completions"

    @property
    def models_endpoint(self) -> str:
        base = (self.base or "").rstrip("/")
        if base.endswith("/chat/completions"):
            base = base[: -len("/chat/completions")]
        return base + "/models"

    @property
    def is_local(self) -> bool:
        b = self.base or ""
        return any(h in b for h in ("127.0.0.1", "localhost", "0.0.0.0", "192.168.", "10.")) \
            or (self.provider in PROVIDERS and PROVIDERS[self.provider].local)

    def masked(self) -> Dict[str, Any]:
        """给前端看的配置（Key 只留尾巴）。"""
        k = self.key or ""
        return {"provider": self.provider, "base": self.base, "model": self.model,
                "key_set": bool(k), "key_hint": (k[:4] + "…" + k[-4:]) if len(k) > 12 else ("已设置" if k else ""),
                "temperature": self.temperature, "batch": self.batch,
                "glossary_lines": len(parse_glossary(self.glossary)),
                "context_lines": self.context_lines, "is_local": self.is_local}


def _env(*names: str) -> str:
    for n in names:
        v = os.environ.get(n)
        if v:
            return v.strip()
    return ""


def load_config(cfg: Optional[dict] = None, provider: str = "",
                overrides: Optional[dict] = None) -> LLMConfig:
    """优先级：显式 overrides > 环境变量 > 传入 cfg > 服务商预设。"""
    cfg = dict(cfg or {})
    pname = (provider or cfg.get("provider") or _env("MANGA_LLM_PROVIDER") or "").strip().lower()
    preset = PROVIDERS.get(pname)

    # 环境变量要能覆盖服务商预设：Docker 里把 ollama 地址设成容器内网的
    # http://ollama:11434/v1，若让 preset 的 127.0.0.1 抢先，webapp 会连自己、
    # 必然失败。顺序与上面文档字符串一致：环境变量 > 服务商预设。
    base = (cfg.get("base") or cfg.get("api_base")
            or _env("MANGA_LLM_BASE", "MANGA18_API_BASE")
            or (preset.base if preset else "") or "")
    model = (cfg.get("model")
             or _env("MANGA_LLM_MODEL", "MANGA18_MODEL")
             or (preset.model if preset else "") or "")
    key = (cfg.get("key") or cfg.get("api_key") or ""
           or _env("MANGA_LLM_KEY", "MANGA18_API_KEY"))

    def num(name: str, default, cast=float):
        v = cfg.get(name)
        if v in (None, ""):
            v = _env("MANGA_LLM_" + name.upper())
        if v in (None, ""):
            return default
        try:
            return cast(v)
        except (TypeError, ValueError):
            return default

    c = LLMConfig(
        provider=pname, base=base.rstrip("/"), key=key, model=model,
        temperature=num("temperature", 0.3),
        max_tokens=num("max_tokens", 4096, int),
        timeout=num("timeout", DEFAULT_TIMEOUT),
        retries=num("retries", MAX_RETRIES, int),
        proxy=cfg.get("proxy") or _env("MANGA_LLM_PROXY") or "",
        json_mode=bool(cfg.get("json_mode", True)),
        batch=max(1, num("batch", DEFAULT_BATCH, int)),
        char_budget=max(400, num("char_budget", DEFAULT_CHAR_BUDGET, int)),
        concurrency=max(1, num("concurrency", 4, int)),
        glossary=cfg.get("glossary") or _env("MANGA_LLM_GLOSSARY") or "",
        context_lines=max(0, num("context_lines", 8, int)),
        target=cfg.get("target") or "简体中文",
    )
    for k, v in (overrides or {}).items():
        if v not in (None, ""):
            setattr(c, k, v)
    return c


# --------------------------------------------------------------------------
# 错误
# --------------------------------------------------------------------------
class LLMError(RuntimeError):
    """可预期的接口错误，消息直接给用户看。"""


def _http_hint(code: int, cfg: LLMConfig, body: str) -> str:
    snippet = re.sub(r"\s+", " ", (body or ""))[:200]
    if code == 401:
        return ("API Key 无效或没有权限（HTTP 401）。检查 Key 是否填对、是否过期；"
                f"当前服务商：{cfg.provider or '自定义'}。{snippet}")
    if code == 403:
        return f"没有访问权限（HTTP 403）。可能是 Key 未开通该模型，或地区限制。{snippet}"
    if code == 404:
        return (f"接口地址或模型名不对（HTTP 404）：{cfg.base} / {cfg.model}。"
                "base 一般要以 /v1 结尾（Ollama 是 /v1，智谱是 /api/paas/v4）。"
                f"{snippet}")
    if code == 429:
        return "请求被限流（HTTP 429）。把「翻译并发」降到 1~2，或换付费档。"
    if code == 400 and "response_format" in (body or ""):
        return "该服务不支持 JSON 模式（response_format），已自动降级重试。"
    if 500 <= code < 600:
        return f"服务端错误（HTTP {code}），稍后重试。{snippet}"
    return f"接口返回 HTTP {code}：{snippet}"


# --------------------------------------------------------------------------
# 客户端
# --------------------------------------------------------------------------
class LLMClient:
    """OpenAI 兼容的 /chat/completions 客户端（纯标准库，线程安全）。"""

    def __init__(self, cfg: LLMConfig, log: Optional[Callable[[str], None]] = None) -> None:
        self.cfg = cfg
        self.log = log or (lambda m: None)
        self._lock = threading.Lock()
        self._sem = threading.BoundedSemaphore(cfg.concurrency)
        self.calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self._json_mode_ok = cfg.json_mode
        self._opener = self._build_opener()

    # -- 传输 ------------------------------------------------------------
    def _build_opener(self) -> urllib.request.OpenerDirector:
        handlers: List[urllib.request.BaseHandler] = []
        if self.cfg.proxy:
            handlers.append(urllib.request.ProxyHandler(
                {"http": self.cfg.proxy, "https": self.cfg.proxy}))
        else:
            handlers.append(urllib.request.ProxyHandler())     # 跟随系统代理
        return urllib.request.build_opener(*handlers)

    def check(self) -> None:
        if not self.cfg.base:
            raise LLMError("还没有配置大模型接口地址。\n" + describe_providers())
        if not self.cfg.model:
            raise LLMError("还没有指定模型名（--llm-model / 界面里填「模型」）。")
        if not self.cfg.key and not self.cfg.is_local:
            raise LLMError(
                "还没有配置大模型 API Key。三种给法，任选一种：\n"
                "  1) 界面「设置 → 大模型」里填\n"
                "  2) 环境变量 MANGA_LLM_KEY=sk-xxxxx\n"
                "  3) 用本机模型（Ollama / vLLM），不需要 Key\n\n"
                + describe_providers())

    def _post(self, url: str, payload: dict, timeout: float) -> Tuple[int, str]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.cfg.key:
            headers["Authorization"] = "Bearer " + self.cfg.key
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                return resp.status, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")

    def chat(self, messages: Sequence[dict], max_tokens: Optional[int] = None,
             temperature: Optional[float] = None, json_mode: Optional[bool] = None) -> str:
        """发一次对话，返回文本。失败按指数退避重试。"""
        self.check()
        payload: Dict[str, Any] = {
            "model": self.cfg.model,
            "messages": list(messages),
            "temperature": self.cfg.temperature if temperature is None else temperature,
            "max_tokens": max_tokens or self.cfg.max_tokens,
        }
        want_json = self._json_mode_ok if json_mode is None else (json_mode and self._json_mode_ok)
        if want_json:
            payload["response_format"] = {"type": "json_object"}

        last = ""
        for attempt in range(1, max(1, self.cfg.retries) + 1):
            try:
                with self._sem:
                    code, raw = self._post(self.cfg.endpoint, payload, self.cfg.timeout)
                if code == 200:
                    self._count_usage(raw)
                    return _extract_content(raw)
                if code in (400, 422) and "response_format" in raw and want_json:
                    # 有些服务（智谱旧版、部分本地框架）不认 JSON 模式：
                    # 去掉再试一次，不要因此判死刑
                    self._json_mode_ok = False
                    payload.pop("response_format", None)
                    want_json = False
                    self.log("  · 该服务不支持 JSON 模式，已自动降级为提示词约束")
                    continue
                last = _http_hint(code, self.cfg, raw)
                if code in (400, 401, 403, 404):
                    raise LLMError(last)          # 配置问题，重试没意义
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                last = (f"连不上 {urllib.parse.urlsplit(self.cfg.base).netloc or self.cfg.base}："
                        f"{type(e).__name__}: {e}")
                if self.cfg.is_local:
                    last += ("\n  本机模型服务没起来？Ollama：ollama serve；vLLM：见 docs/LLM_GPU.md"
                             "\n  v3「自动」翻译后端会跳过未监听的本机 LLM，改用离线 NLLB / 免费链")
            if attempt < self.cfg.retries:
                time.sleep(min(8.0, 0.8 * (2 ** (attempt - 1))) + random.random() * 0.3)
        raise LLMError(last or "大模型接口调用失败（未知原因）")

    def _count_usage(self, raw: str) -> None:
        try:
            u = json.loads(raw).get("usage") or {}
        except Exception:  # noqa: BLE001
            return
        with self._lock:
            self.calls += 1
            self.prompt_tokens += int(u.get("prompt_tokens") or 0)
            self.completion_tokens += int(u.get("completion_tokens") or 0)

    def usage(self) -> Dict[str, int]:
        with self._lock:
            return {"calls": self.calls, "prompt_tokens": self.prompt_tokens,
                    "completion_tokens": self.completion_tokens,
                    "total_tokens": self.prompt_tokens + self.completion_tokens}

    # -- 便捷 ------------------------------------------------------------
    def chat_json(self, system: str, user: str, max_tokens: Optional[int] = None) -> Any:
        text = self.chat([{"role": "system", "content": system},
                          {"role": "user", "content": user}], max_tokens=max_tokens)
        return extract_json(text)

    def list_models(self) -> List[str]:
        """GET /models。有的服务不实现，返回空列表而不是报错。"""
        if not self.cfg.base:
            return []
        url = self.cfg.models_endpoint
        headers = {}
        if self.cfg.key:
            headers["Authorization"] = "Bearer " + self.cfg.key
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with self._opener.open(req, timeout=min(20.0, self.cfg.timeout)) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001
            return []
        items = data.get("data") if isinstance(data, dict) else data
        out: List[str] = []
        for it in items or []:
            if isinstance(it, dict):
                mid = it.get("id") or it.get("name")
                if mid:
                    out.append(str(mid))
            elif isinstance(it, str):
                out.append(it)
        return sorted(set(out))

    def probe(self) -> Dict[str, Any]:
        """真连一次：验证 Key、模型名、网络。界面「测试连接」用它。"""
        t0 = time.time()
        reply = self.chat([{"role": "user", "content": "只回复两个字：可用"}],
                          max_tokens=16, temperature=0, json_mode=False)
        return {"ok": True, "reply": reply.strip()[:60],
                "ms": int((time.time() - t0) * 1000),
                "model": self.cfg.model, "base": self.cfg.base,
                "usage": self.usage(), "models": self.list_models()[:50]}


def _extract_content(raw: str) -> str:
    """从 OpenAI 响应里取出正文。兼容 content 为数组的分片格式。"""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise LLMError(f"接口返回的不是 JSON（{e}）：{raw[:200]}") from e
    if isinstance(data, dict) and data.get("error"):
        err = data["error"]
        msg = err.get("message") if isinstance(err, dict) else str(err)
        raise LLMError(f"接口报错：{msg}")
    try:
        msg = data["choices"][0]["message"]
    except (KeyError, IndexError, TypeError) as e:
        raise LLMError(f"接口返回结构不认识：{raw[:200]}") from e
    content = msg.get("content")
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, dict) and p.get("type") in ("text", "output_text"):
                parts.append(str(p.get("text") or ""))
            elif isinstance(p, str):
                parts.append(p)
        content = "".join(parts)
    return str(content or "")


# --------------------------------------------------------------------------
# JSON 解析（模型经常带 ```json 围栏或前后废话）
# --------------------------------------------------------------------------
def extract_json(text: str) -> Any:
    s = (text or "").strip()
    if not s:
        raise LLMError("模型返回空内容")
    s = re.sub(r"^```(?:json)?\s*", "", s)
    s = re.sub(r"\s*```$", "", s).strip()
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        pass
    # 扫出第一个完整的 {...} 或 [...]
    for opener, closer in (("{", "}"), ("[", "]")):
        start = s.find(opener)
        if start < 0:
            continue
        depth = 0
        in_str = False
        esc = False
        for i in range(start, len(s)):
            ch = s[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == opener:
                depth += 1
            elif ch == closer:
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(s[start:i + 1])
                    except json.JSONDecodeError:
                        break
    raise LLMError(f"模型没按 JSON 输出：{s[:200]}")


# --------------------------------------------------------------------------
# 术语表
# --------------------------------------------------------------------------
def parse_glossary(text: str) -> "OrderedDict[str, str]":
    """支持 `A=爱丽丝`、`A -> 爱丽丝`、`A：爱丽丝`，一行一条；# 开头是注释。

    也接受文件路径（存在就读文件）。重复的以第一次为准 —— 手写术语表里
    越靠前通常越权威。
    """
    raw = (text or "").strip()
    if not raw:
        return OrderedDict()
    if "\n" not in raw and os.path.isfile(raw):
        try:
            raw = open(raw, encoding="utf-8").read()
        except OSError:
            return OrderedDict()
    out: "OrderedDict[str, str]" = OrderedDict()
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.split(r"\s*(?:=>|->|=|：|:)\s*", line, maxsplit=1)
        if len(m) != 2 or not m[0] or not m[1]:
            continue
        k, v = m[0].strip(), m[1].strip()
        if len(k) > 60 or len(v) > 60:
            continue
        out.setdefault(k, v)
        if len(out) >= 80:
            break
    return out


# --------------------------------------------------------------------------
# 翻译器
# --------------------------------------------------------------------------
SYSTEM_PROMPT = """你是资深漫画汉化组译者，把漫画对白翻成{target}。

输入是一个 JSON 对象：
{{"lang":"<源语言>","lines":[{{"i":1,"t":"原文"}},{{"i":2,"t":"原文"}}]}}
其中 lang 是整页的主要语言（en/ko/ja/zh/other），lines 是同一页上所有气泡/旁白/拟声词。

只输出一个 JSON 对象，不要解释、不要 markdown 围栏：
{{"zh":[{{"i":1,"t":"译文"}},{{"i":2,"t":"译文"}}]}}

硬性要求：
- 输出的 i 必须和输入一一对应，不增不减、不合并、不拆分。
- 译文简短口语化，符合中文漫画阅读习惯，不要逐字直译，不要加解释。
- 人名、地名、专有名词保持原文或音译，前后一致；有术语表时以术语表为准。
- 拟声词译成中文音效（砰！/ 哗啦—— / 咚咚），保留声音感。
- 原文本来就是中文的，原样返回。
- 认不清或无意义的碎片（单个符号、页码）返回空字符串 ""。
- 译文里不要出现换行符。"""

# 韩漫最容易翻车的地方：一是敬语/半语一律翻成同一个语气，二是称呼直接音译，
# 三是把 OCR 断行当断句。只在 lang=ko 时追加，不污染英日漫的提示词。
KOREAN_HINT = """韩语专项要求：
- 존댓말（敬语）用自然中文敬体，「하세요/습니다」不要硬翻成「您」；반말（半语、平语）用简短口语，别擅自加敬称。
- 称呼按关系意译：오빠/언니/누나/형 译「哥哥/姐姐」，선배 译「前辈」，아저씨/아줌마 译「大叔/大婶」；名字才音译。
- 「야/어이/세상에/헐」之类语气词译成「喂/喂喂/天哪/靠」，不要留韩文或逐字直译。
- 韩语常省略主语，中文也别硬补「我/你」；OCR 断行造成的半句要按同一句理解。
- 拟声词（우와/쿵/툭）译成中文漫画音效，保留感叹号与破折号。"""

USER_TMPL = """源语言：{lang}
本页共 {n} 条，请逐条翻译：
{lines}"""


@dataclass
class LLMStats:
    batches: int = 0
    lines: int = 0
    failed: int = 0
    cached: int = 0


class LLMTranslator:
    """整页批量翻译。接口与 FreeTranslator / LocalTranslator 对齐。"""

    def __init__(self, cfg: LLMConfig, log: Optional[Callable[[str], None]] = None,
                 client: Optional[LLMClient] = None,
                 glossary: Optional[Any] = None,
                 context_lines: Optional[int] = None) -> None:
        self.cfg = cfg
        self.log = log or (lambda m: None)
        self.client = client or LLMClient(cfg, log=self.log)
        self.glossary = glossary if isinstance(glossary, dict) else parse_glossary(
            glossary if isinstance(glossary, str) else cfg.glossary)
        self.context_lines = cfg.context_lines if context_lines is None else int(context_lines)
        self.stats = LLMStats()
        self._lock = threading.Lock()
        self._cache: "OrderedDict[str, str]" = OrderedDict()
        self._cache_cap = 4000
        self._recent: Deque[Tuple[str, str]] = deque(maxlen=max(8, self.context_lines * 4))
        self._logged_batches = 0

    # -- 对外 ------------------------------------------------------------
    def translate(self, texts: List[str], src: str = "auto") -> List[str]:
        """翻一组文本。返回等长列表；翻不出来的那条给空串（上层会跳过不嵌）。

        同一页里「！！」「啊……」这种重复气泡很常见，所以**先按文本去重**再送模型：
        一条只花一次钱，翻完回填到所有位置。
        """
        if not texts:
            return []
        out: List[Optional[str]] = [None] * len(texts)
        uniq: "OrderedDict[str, List[int]]" = OrderedDict()
        for idx, t in enumerate(texts):
            s = (t or "").strip()
            if not s:
                out[idx] = ""
            elif _is_chinese(s):
                out[idx] = t            # 已经是中文，别再翻一遍
            elif s in self._cache:
                out[idx] = self._cache[s]
                self.stats.cached += 1
            else:
                uniq.setdefault(s, []).append(idx)

        if uniq:
            items = list(uniq.keys())
            # key 是 items 里的下标；模型看到的是 1..N 的序号，见 _translate_batch
            for batch in self._make_batches(list(enumerate(items))):
                got = self._translate_batch(batch, src)
                for key, zh in got.items():
                    s = items[key]
                    if zh:
                        self._remember(s, zh)
                        for idx in uniq[s]:
                            out[idx] = zh
                    else:
                        self.stats.failed += len(uniq[s])
        self._maybe_log()
        return [("" if v is None else v) for v in out]

    def flush(self) -> None:
        return None

    def summary(self) -> str:
        u = self.client.usage()
        if not u["calls"]:
            return ""
        return (f"大模型：{u['calls']} 次请求 / {self.stats.lines} 条 / "
                f"token 输入 {u['prompt_tokens']} 输出 {u['completion_tokens']}"
                + (f" / 失败 {self.stats.failed} 条" if self.stats.failed else ""))

    # -- 批处理 ----------------------------------------------------------
    def _make_batches(self, items: Sequence[Tuple[int, str]]) -> List[List[Tuple[int, str]]]:
        """按条数和字符预算切批。一条超长（旁白框）也单独成批，不截断。"""
        batches: List[List[Tuple[int, str]]] = []
        cur: List[Tuple[int, str]] = []
        chars = 0
        for i, t in items:
            n = len(t or "")
            if cur and (len(cur) >= self.cfg.batch or chars + n > self.cfg.char_budget):
                batches.append(cur)
                cur, chars = [], 0
            cur.append((i, t))
            chars += n
        if cur:
            batches.append(cur)
        return batches

    def _translate_batch(self, batch: List[Tuple[int, str]], src: str) -> Dict[int, str]:
        """batch 是 [(key, 原文)]，key 只在本页内有效。

        提示词里给模型看的是 **1..N** 的序号（人对人、模型对模型都更自然），
        回来再按序号映射回 key —— 不能让模型直接面对 0 这种下标，它经常从 1 开始数。
        """
        self.stats.batches += 1
        self.stats.lines += len(batch)
        lines = "\n".join(f"{n}. {t}" for n, (_, t) in enumerate(batch, 1))
        user = USER_TMPL.format(lang=src if src in ("en", "ko", "ja", "zh") else "auto",
                                n=len(batch), lines=lines)
        extra = self._extra_prompt()
        if src == "ko":
            extra = (extra + "\n" + KOREAN_HINT) if extra else KOREAN_HINT
        if extra:
            user += "\n\n" + extra

        try:
            obj = self.client.chat_json(
                SYSTEM_PROMPT.format(target=self.cfg.target), user,
                max_tokens=max(512, min(self.cfg.max_tokens, 64 + len(batch) * 80)))
            got = self._parse_reply(obj, batch)
        except LLMError as e:
            self.log(f"  · 大模型这一批失败（{len(batch)} 条）：{str(e).splitlines()[0]}")
            got = {}

        missing = [(k, t) for k, t in batch if not got.get(k)]
        if missing and len(missing) < len(batch):
            # 只补缺的几条，别整批重来（重来既慢又可能再错）
            got.update(self._retry_single(missing, src))
        elif missing and len(batch) > 1:
            got.update(self._retry_single(missing, src))
        return got

    def _retry_single(self, missing: List[Tuple[int, str]], src: str) -> Dict[int, str]:
        out: Dict[int, str] = {}
        for k, t in missing:
            try:
                obj = self.client.chat_json(
                    SYSTEM_PROMPT.format(target=self.cfg.target),
                    f'源语言：{src}\n只翻这一条，输出 {{"zh":[{{"i":1,"t":"译文"}}]}}：\n1. {t}',
                    max_tokens=256)
                got = self._parse_reply(obj, [(k, t)])
                if got.get(k):
                    out[k] = got[k]
            except LLMError:
                out[k] = ""
        return out

    def _parse_reply(self, obj: Any, batch: List[Tuple[int, str]]) -> Dict[int, str]:
        """把模型输出映射回 key。兼容三种写法：
        {"zh":[{"i":1,"t":"..."}]} / {"zh":["...","..."]} / ["...","..."]
        序号是 1..N；模型偶尔给 0..N-1，也认。
        """
        keys = [k for k, _ in batch]
        n = len(keys)

        def by_no(no: Any, pos: int) -> Optional[int]:
            try:
                d = int(no)
            except (TypeError, ValueError):
                return keys[pos] if pos < n else None
            if 1 <= d <= n:
                return keys[d - 1]
            if 0 <= d < n:
                return keys[d]
            return None

        raw_items: Any = obj
        if isinstance(obj, dict):
            for key in ("zh", "translation", "translations", "lines", "result", "data"):
                if key in obj:
                    raw_items = obj[key]
                    break
            else:
                if "i" in obj and ("t" in obj or "zh" in obj):
                    raw_items = [obj]
        out: Dict[int, str] = {}
        if isinstance(raw_items, list):
            for pos, item in enumerate(raw_items):
                if isinstance(item, dict):
                    k = by_no(item.get("i", item.get("index", item.get("id"))), pos)
                    val = item.get("t", item.get("zh", item.get("text", item.get("translation"))))
                    if k is not None and isinstance(val, str):
                        out[k] = _clean(val)
                elif isinstance(item, str) and pos < n:
                    out[keys[pos]] = _clean(item)
        return {k: v for k, v in out.items() if v != ""}

    def _extra_prompt(self) -> str:
        bits: List[str] = []
        if self.glossary:
            pairs = list(self.glossary.items())[:40]
            bits.append("术语表（必须遵守）：\n" + "\n".join(f"  {k} = {v}" for k, v in pairs))
        if self.context_lines and self._recent:
            pairs = list(self._recent)[-self.context_lines:]
            bits.append("前文对照（只用于保持人名和称呼一致，不要照抄、不要输出）：\n"
                        + "\n".join(f"  {s} → {z}" for s, z in pairs))
        return "\n\n".join(bits)

    def _remember(self, src: str, zh: str) -> None:
        with self._lock:
            self._cache[src] = zh
            self._cache.move_to_end(src)
            if len(self._cache) > self._cache_cap:
                self._cache.popitem(last=False)
            self._recent.append((src, zh))

    def _maybe_log(self) -> None:
        if self.stats.batches and self.stats.batches % 5 == 0 and \
                self.stats.batches != self._logged_batches:
            self._logged_batches = self.stats.batches
            self.log("  · " + self.summary())


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------
def _clean(s: str) -> str:
    """去掉模型爱加的东西：换行、首尾引号、『译文：』前缀。"""
    s = str(s).replace("\r", " ").replace("\n", " ").strip()
    s = re.sub(r"^(译文|翻译|中文)\s*[:：]\s*", "", s)
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'“”":
        s = s[1:-1].strip()
    return s


def _is_chinese(s: str) -> bool:
    """是否已经是中文（没有假名/谚文，且汉字占比够高）。"""
    if not s:
        return False
    if re.search(r"[\u3040-\u30ff\uac00-\ud7af]", s):
        return False
    han = len(re.findall(r"[\u4e00-\u9fff]", s))
    letters = len(re.findall(r"[A-Za-z\u4e00-\u9fff]", s))
    return han >= 2 and letters > 0 and han / letters >= 0.6


# --------------------------------------------------------------------------
# 自检 / 命令行
# --------------------------------------------------------------------------
def _selftest() -> int:
    checks: List[Tuple[str, bool, object]] = []

    def ok(name: str, cond: bool, got: object = "") -> None:
        checks.append((name, bool(cond), got))

    ok("预设含 deepseek", "deepseek" in PROVIDERS)
    ok("本地预设标记正确", PROVIDERS["ollama"].local and PROVIDERS["vllm"].local)
    ok("预设都有 label", all(p.label for p in PROVIDERS.values()))
    cfg = load_config({"provider": "deepseek", "key": "sk-test"})
    ok("预设带出 base", cfg.base == "https://api.deepseek.com/v1", cfg.base)
    ok("预设带出 model", cfg.model == "deepseek-chat", cfg.model)
    ok("endpoint 拼接", cfg.endpoint.endswith("/chat/completions"), cfg.endpoint)
    ok("models 端点", cfg.models_endpoint.endswith("/models"), cfg.models_endpoint)
    ok("本机判定", load_config({"provider": "ollama"}).is_local)
    ok("Key 掩码不泄露", "sk-test" not in str(cfg.masked()), cfg.masked())

    g = parse_glossary("Alice=爱丽丝\nBob -> 鲍勃\n# 注释\nCarol：卡罗尔\n坏行")
    ok("术语表解析", list(g.items()) == [("Alice", "爱丽丝"), ("Bob", "鲍勃"),
                                       ("Carol", "卡罗尔")], g)

    obj = extract_json('```json\n{"zh":[{"i":1,"t":"你好"}]}\n```')
    ok("围栏 JSON", isinstance(obj, dict), obj)
    obj2 = extract_json('好的，结果如下：{"zh":[{"i":1,"t":"嗨"}]} 希望有帮助')
    ok("前后有废话", isinstance(obj2, dict), obj2)
    obj3 = extract_json('[{"i":1,"t":"甲"},{"i":2,"t":"乙"}]')
    ok("裸数组", isinstance(obj3, list) and len(obj3) == 2, obj3)

    # 用假客户端跑一遍批处理与映射，不联网
    class FakeClient(LLMClient):
        def __init__(self):  # noqa: D401
            self.cfg = LLMConfig()
            self.calls = 0
            self.prompt_tokens = 0
            self.completion_tokens = 0

        def usage(self):
            return {"calls": self.calls, "prompt_tokens": 10, "completion_tokens": 5,
                    "total_tokens": 15}

        def chat_json(self, system, user, max_tokens=None):
            self.calls += 1
            # 按提示词里的序号回，验证 1..N → key 的映射
            nums = re.findall(r"^(\d+)\. ", user, re.M)
            return {"zh": [{"i": int(n), "t": f"译{n}"} for n in nums]}

    t = LLMTranslator(LLMConfig(batch=3), client=FakeClient(), glossary="Alice=爱丽丝")
    got = t.translate(["Hello", "Bye", "Thanks", "Hello"], src="en")
    ok("返回等长", len(got) == 4, got)
    ok("映射正确", got[0] == "译1" and got[1] == "译2" and got[2] == "译3", got)
    ok("同页重复文本只翻一次", got[0] == got[3] and t.stats.lines == 3, (got, t.stats))
    ok("中文不翻", t.translate(["这是中文"], "zh") == ["这是中文"])
    ok("空串不炸", t.translate(["", "  "]) == ["", ""])
    ok("二次调用走缓存", t.translate(["Hello"], "en") == ["译1"] and t.stats.cached >= 1, t.stats)

    bad = 0
    print("大模型翻译模块自检\n" + "=" * 56)
    for name, cond, got in checks:
        print(("  √ " if cond else "  × ") + name)
        if not cond:
            bad += 1
            print(f"      实际：{got!r}")
    print("=" * 56)
    print(f"{len(checks) - bad}/{len(checks)} 项通过")
    return 0 if not bad else 1


def main(argv: Optional[Sequence[str]] = None) -> int:
    argv = list(argv if argv is not None else os.sys.argv[1:])
    if "--probe" in argv:
        cfg = load_config({})
        print(f"接口：{cfg.base or '(未配置)'}\n模型：{cfg.model or '(未配置)'}")
        client = LLMClient(cfg, log=print)
        try:
            info = client.probe()
            print(f"√ 连接成功（{info['ms']} ms）：{info['reply']}")
            if info["models"]:
                print("可用模型：" + "、".join(info["models"][:12]))
            return 0
        except LLMError as e:
            print(f"× {e}")
            return 2
    print(describe_providers())
    return _selftest()


if __name__ == "__main__":
    raise SystemExit(main())
