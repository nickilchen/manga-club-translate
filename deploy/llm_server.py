#!/usr/bin/env python3
"""本机 OpenAI 兼容推理服务（transformers 直接加载）

给 Ollama 不支持的模型（自定义架构的 safetensors）提供 /v1/chat/completions 接口，
这样 webapp 的「大模型翻译」可以把它当成一个普通的 OpenAI 兼容服务来用。

用法：
  python deploy/llm_server.py --model /workspace/models/qwenputer-fs \
      --served-name qwenputer-fs --port 11435

接口：
  GET  /health
  GET  /v1/models
  POST /v1/chat/completions   （支持 stream=false，stream=true 逐块返回）
"""
from __future__ import annotations

import argparse
import json
import os
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

import torch
from fastapi import FastAPI
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

app = FastAPI(title="local-llm-server")

MODEL = None
TOKENIZER = None
SERVED_NAME = "local-model"
GEN_LOCK = threading.Lock()
ARGS = None


class ChatRequest(BaseModel):
    model: Optional[str] = None
    messages: List[Dict[str, Any]]
    temperature: Optional[float] = None
    top_p: Optional[float] = None
    max_tokens: Optional[int] = None
    stream: Optional[bool] = False
    # 其余字段（response_format / stop 等）忽略即可，避免 422
    model_config = {"extra": "allow"}


def _build_prompt(messages: List[Dict[str, Any]]) -> str:
    """把 OpenAI messages 套上模型的 chat template。"""
    try:
        return TOKENIZER.apply_chat_template(
            messages, tokenize=False, add_generation_prompt=True
        )
    except Exception:
        # 模板不支持复杂 content 时退化为纯文本拼接
        parts = []
        for m in messages:
            c = m.get("content")
            if isinstance(c, list):
                c = "".join(x.get("text", "") for x in c if isinstance(x, dict))
            parts.append(f"{m.get('role', 'user')}: {c}")
        parts.append("assistant:")
        return "\n".join(parts)


def _generate(prompt: str, temperature: float, top_p: float, max_tokens: int):
    """返回 (新生成文本, prompt_tokens, completion_tokens)。"""
    inputs = TOKENIZER(prompt, return_tensors="pt", add_special_tokens=False)
    input_ids = inputs["input_ids"]
    n_in = int(input_ids.shape[1])
    gen_kwargs: Dict[str, Any] = {
        "max_new_tokens": max_tokens,
        "do_sample": temperature > 0.01,
    }
    if temperature > 0.01:
        gen_kwargs["temperature"] = temperature
        gen_kwargs["top_p"] = top_p
    with GEN_LOCK, torch.inference_mode():
        out = MODEL.generate(**inputs, **gen_kwargs)
    new_tokens = out[0][n_in:]
    text = TOKENIZER.decode(new_tokens, skip_special_tokens=True)
    return text, n_in, int(new_tokens.shape[0])


@app.get("/health")
def health():
    return {"status": "ok", "model": SERVED_NAME, "loaded": MODEL is not None}


@app.get("/v1/models")
def list_models():
    return {
        "object": "list",
        "data": [{"id": SERVED_NAME, "object": "model", "owned_by": "local"}],
    }


@app.post("/v1/chat/completions")
def chat_completions(req: ChatRequest):
    temperature = 0.3 if req.temperature is None else float(req.temperature)
    top_p = 0.9 if req.top_p is None else float(req.top_p)
    max_tokens = int(req.max_tokens or 512)
    max_tokens = max(1, min(max_tokens, 2048))

    prompt = _build_prompt(req.messages)
    t0 = time.time()
    text, n_in, n_out = _generate(prompt, temperature, top_p, max_tokens)
    elapsed = round(time.time() - t0, 2)

    cid = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())
    usage = {
        "prompt_tokens": n_in,
        "completion_tokens": n_out,
        "total_tokens": n_in + n_out,
    }

    if req.stream:
        def gen():
            chunk = {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": created,
                "model": SERVED_NAME,
                "choices": [{
                    "index": 0,
                    "delta": {"role": "assistant", "content": text},
                    "finish_reason": None,
                }],
            }
            yield "data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n"
            done = {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": created,
                "model": SERVED_NAME,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": usage,
            }
            yield "data: " + json.dumps(done, ensure_ascii=False) + "\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")

    return JSONResponse({
        "id": cid,
        "object": "chat.completion",
        "created": created,
        "model": SERVED_NAME,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": text},
            "finish_reason": "stop",
        }],
        "usage": usage,
        "x_elapsed": elapsed,
    })


def main() -> int:
    global MODEL, TOKENIZER, SERVED_NAME, ARGS

    ap = argparse.ArgumentParser(description="本机 OpenAI 兼容推理服务")
    ap.add_argument("--model", required=True, help="模型目录（safetensors + config.json）")
    ap.add_argument("--served-name", default="", help="对外暴露的模型名（默认取目录名）")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=11435)
    ap.add_argument("--threads", type=int, default=0, help="CPU 线程数（默认用一半核）")
    a = ap.parse_args()
    ARGS = a

    SERVED_NAME = a.served_name or os.path.basename(os.path.abspath(a.model))
    threads = a.threads or max(4, (os.cpu_count() or 8) // 2)
    torch.set_num_threads(threads)

    from transformers import AutoModelForCausalLM, AutoTokenizer

    print(f"[llm_server] 加载 tokenizer: {a.model}", flush=True)
    TOKENIZER = AutoTokenizer.from_pretrained(a.model, trust_remote_code=False)
    print(f"[llm_server] 加载模型（bf16, CPU, threads={threads}）...", flush=True)
    t0 = time.time()
    MODEL = AutoModelForCausalLM.from_pretrained(
        a.model,
        dtype=torch.bfloat16,
        low_cpu_mem_usage=True,
        trust_remote_code=False,
    )
    MODEL.eval()
    print(f"[llm_server] 模型就绪，用时 {time.time() - t0:.1f}s，对外模型名={SERVED_NAME}", flush=True)

    import uvicorn

    uvicorn.run(app, host=a.host, port=a.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
