# -*- coding: utf-8 -*-
"""对照实验：optionalPayload 各开关对识别结果的影响。

两个待解的问题：
  1. 003 页耗时 223s 且漏掉明显的白气泡 —— 是偶发还是稳定复现？
  2. 008 页整页被判成 image，一条文字都没有 —— useOcrForImageBlock 能否救回来？
"""
import json
import sys
import time
import urllib.request
from pathlib import Path

JOB_URL = "https://paddleocr.aistudio-app.com/api/v2/ocr/jobs"
TOKEN = "a9c1713fbd18f2f1c066fd6cbe3cbe5e28e87017"
MODEL = "PaddleOCR-VL-1.6"
CH = Path(r"C:/Users/wx/Downloads/Manga18/Secret Class/Chapter 317")


def post_multipart(url, headers, fields, file_path):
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
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.loads(r.read().decode("utf-8"))


def read_page(path, headers, optional):
    fields = {"model": MODEL, "optionalPayload": json.dumps(optional)}
    r = post_multipart(JOB_URL, headers, fields, path)
    job = r["data"]["jobId"]
    t0 = time.time()
    while True:
        st = get_json(f"{JOB_URL}/{job}", headers)["data"]
        if st.get("state") == "done":
            break
        if st.get("state") == "failed":
            raise RuntimeError(st.get("errorMsg"))
        if time.time() - t0 > 600:
            raise TimeoutError("轮询超过 10 分钟")
        time.sleep(2)
    raw = urllib.request.urlopen(st["resultUrl"]["jsonUrl"], timeout=180).read()
    d = json.loads(raw.decode("utf-8").strip().splitlines()[0])["result"]
    return d["layoutParsingResults"][0]["prunedResult"], time.time() - t0


BASE = {"useDocOrientationClassify": False, "useDocUnwarping": False,
        "useChartRecognition": False}


def show(tag, pr, cost):
    blocks = pr.get("parsing_res_list") or []
    print(f"\n[{tag}] {pr['width']}x{pr['height']}  {len(blocks)} 块  {cost:.1f}s")
    for b in blocks:
        x0, y0, x1, y1 = [round(v) for v in b["block_bbox"]]
        txt = b["block_content"].replace("\n", "\\n")
        print(f"   {b['block_label']:<6} ({x0:4d},{y0:4d},{x1:4d},{y1:4d}) "
              f"{x1 - x0:4d}x{y1 - y0:<4d} {txt[:64]!r}")
    ms = pr.get("model_settings") or {}
    print("   model_settings:", {k: v for k, v in ms.items()
                                 if isinstance(v, (bool, int, str))})


def main():
    headers = {"Authorization": f"bearer {TOKEN}"}
    which = sys.argv[1] if len(sys.argv) > 1 else "all"

    if which in ("all", "003"):
        for i in (1, 2):
            pr, cost = read_page(CH / "003.jpg", headers, BASE)
            show(f"003 复现第 {i} 次", pr, cost)

    if which in ("all", "008"):
        op = dict(BASE, useOcrForImageBlock=True)
        pr, cost = read_page(CH / "008.jpg", headers, op)
        show("008 +useOcrForImageBlock", pr, cost)

    if which in ("all", "001"):
        op = dict(BASE, useOcrForImageBlock=True)
        pr, cost = read_page(CH / "001.jpg", headers, op)
        show("001 +useOcrForImageBlock（对照）", pr, cost)


if __name__ == "__main__":
    main()
