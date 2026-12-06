# -*- coding: utf-8 -*-
"""VLM 气泡识别 worker（独立进程，使用 .vlvenv 的 transformers 4.57）

用法: python vl_worker.py <job.json>
job.json: {"images": ["/path/0.png", ...]}
stdout 每行一个 JSON: {"i":0,"text":"...","elapsed":2.5} / {"error":"..."}
日志一律写 stderr，避免污染 stdout。
"""
import os, sys, json, time

os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

import torch
from PIL import Image
import unicodedata

MD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "models", "vl_manga")
torch.set_num_threads(os.cpu_count() or 4)


def log(msg):
    print(str(msg), file=sys.stderr, flush=True)


def normalize(text):
    """全角→半角（日文微调副作用），统一引号，压缩空白"""
    t = unicodedata.normalize("NFKC", text)
    for a, b in [("\u2018", "'"), ("\u2019", "'"), ("\u201c", '"'), ("\u201d", '"'),
                 ("\u3000", " "), ("\u2015", "-"), ("\u2014", "-")]:
        t = t.replace(a, b)
    # 日文行内不应有空格：仅当整行无假名时才压缩空格
    if not any("\u3040" <= c <= "\u30ff" for c in t):
        t = " ".join(t.split())
    return t.strip()


def main():
    job_path = sys.argv[1]
    job = json.load(open(job_path, encoding="utf-8"))
    images = job.get("images", [])
    prompt = job.get("prompt", "OCR:")

    t0 = time.time()
    from transformers import AutoProcessor, AutoModelForCausalLM
    proc = AutoProcessor.from_pretrained(MD, trust_remote_code=True, local_files_only=True)
    model = AutoModelForCausalLM.from_pretrained(
        MD, trust_remote_code=True, local_files_only=True,
        dtype=torch.bfloat16, low_cpu_mem_usage=True)
    model.eval()
    log(f"VLM 加载完成 {time.time()-t0:.1f}s，待识别 {len(images)} 个气泡")

    for idx, p in enumerate(images):
        t0 = time.time()
        try:
            img = Image.open(p).convert("RGB")
            msgs = [{"role": "user", "content": [{"type": "image"}, {"type": "text", "text": prompt}]}]
            text = proc.apply_chat_template(msgs, tokenize=False, add_generation_prompt=True)
            inputs = proc(text=[text], images=[img], return_tensors="pt")
            with torch.no_grad():
                out = model.generate(**inputs, max_new_tokens=192, do_sample=False, use_cache=True)
            raw = proc.batch_decode(out[:, inputs["input_ids"].shape[1]:], skip_special_tokens=True)[0]
            txt = normalize(raw)
            print(json.dumps({"i": idx, "text": txt, "elapsed": round(time.time() - t0, 2)},
                             ensure_ascii=False), flush=True)
        except Exception as e:
            print(json.dumps({"i": idx, "text": "", "error": f"{type(e).__name__}: {str(e)[:150]}"},
                             ensure_ascii=False), flush=True)
    print(json.dumps({"done": True, "total": len(images)}), flush=True)


if __name__ == "__main__":
    main()
