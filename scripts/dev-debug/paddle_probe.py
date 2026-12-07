# -*- coding: utf-8 -*-
"""PaddleOCR-VL 接口探针：把原始返回结构 dump 出来，摸清有没有行级坐标。

接口是「提交任务 → 轮询 → 下载 jsonl」三段式，结果里每个页面是一个
layoutParsingResults 元素。这里把它的键名和嵌套结构全打出来。
"""
import json
import sys
import time
import urllib.request
from pathlib import Path

JOB_URL = "https://paddleocr.aistudio-app.com/api/v2/ocr/jobs"
TOKEN = "a9c1713fbd18f2f1c066fd6cbe3cbe5e28e87017"
MODEL = "PaddleOCR-VL-1.6"

SRC = Path(sys.argv[1] if len(sys.argv) > 1
           else r"C:/Users/wx/Downloads/Manga18/Secret Class/Chapter 317/001.jpg")
OUT = Path(__file__).resolve().parent / "paddle_raw.json"


def post_multipart(url, headers, fields, file_path):
    """手写 multipart 上传，避免为一个探针引入 requests 依赖。"""
    boundary = "----paddleprobe7f3a1b"
    body = bytearray()
    for k, v in fields.items():
        body += f"--{boundary}\r\n".encode()
        body += f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode()
        body += f"{v}\r\n".encode()
    body += f"--{boundary}\r\n".encode()
    body += (f'Content-Disposition: form-data; name="file"; '
             f'filename="{file_path.name}"\r\n').encode()
    body += b"Content-Type: application/octet-stream\r\n\r\n"
    body += file_path.read_bytes()
    body += f"\r\n--{boundary}--\r\n".encode()
    h = dict(headers)
    h["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    req = urllib.request.Request(url, data=bytes(body), headers=h, method="POST")
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read().decode("utf-8"))


def get_json(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read().decode("utf-8"))


def describe(obj, prefix="", depth=0, maxdepth=3, out=None):
    """把 JSON 结构（键名 + 类型 + 样例）打出来。"""
    if out is None:
        out = []
    pad = "  " * depth
    if depth > maxdepth:
        out.append(f"{pad}{prefix}...")
        return out
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, dict):
                out.append(f"{pad}{prefix}{k}: dict({len(v)} keys)")
                describe(v, "", depth + 1, maxdepth, out)
            elif isinstance(v, list):
                out.append(f"{pad}{prefix}{k}: list({len(v)})")
                if v:
                    describe(v[0], "[0] ", depth + 1, maxdepth, out)
            else:
                s = repr(v)
                out.append(f"{pad}{prefix}{k}: {type(v).__name__} = "
                           f"{s[:110]}")
    else:
        out.append(f"{pad}{prefix}{type(obj).__name__} = {repr(obj)[:110]}")
    return out


def main():
    print(f"文件: {SRC}  ({SRC.stat().st_size} bytes)")
    headers = {"Authorization": f"bearer {TOKEN}"}
    fields = {"model": MODEL,
              "optionalPayload": json.dumps({
                  "useDocOrientationClassify": False,
                  "useDocUnwarping": False,
                  "useChartRecognition": False})}

    t0 = time.time()
    r = post_multipart(JOB_URL, headers, fields, SRC)
    print("提交响应:", json.dumps(r, ensure_ascii=False)[:400])
    job_id = r["data"]["jobId"]
    print(f"job id: {job_id}   提交耗时 {time.time() - t0:.1f}s")

    jsonl_url = ""
    while True:
        st = get_json(f"{JOB_URL}/{job_id}", headers)["data"]
        state = st.get("state")
        prog = st.get("extractProgress") or {}
        print(f"  状态={state}  {prog.get('extractedPages')}/{prog.get('totalPages')}"
              f"  {time.time() - t0:.0f}s")
        if state == "done":
            jsonl_url = st["resultUrl"]["jsonUrl"]
            break
        if state == "failed":
            print("失败:", st.get("errorMsg"))
            return 1
        time.sleep(3)

    raw = urllib.request.urlopen(jsonl_url, timeout=180).read().decode("utf-8")
    OUT.write_text(raw, encoding="utf-8")
    print(f"\njsonl 已存 {OUT}  ({len(raw)} 字符)")

    for ln, line in enumerate(raw.strip().splitlines(), 1):
        if not line.strip():
            continue
        result = json.loads(line)["result"]
        print(f"\n=== 第 {ln} 行 result 顶层键: {list(result)} ===")
        for i, res in enumerate(result["layoutParsingResults"]):
            print(f"\n--- layoutParsingResults[{i}] 键: {list(res)} ---")
            for line_desc in describe(res, maxdepth=2):
                print("   ", line_desc)
    return 0


if __name__ == "__main__":
    sys.exit(main())
