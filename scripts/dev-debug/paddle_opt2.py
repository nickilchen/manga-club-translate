# -*- coding: utf-8 -*-
"""对照实验 2：能否拿到更细的框。

- useLayoutDetection=False  —— 关掉版面分析，是否会退化成行级 OCR？
- mergeLayoutBlocks=False   —— 关掉块合并，能否把大区域拆开？
"""
import json
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from paddle_opt import BASE, CH, get_json, post_multipart, show  # noqa: E402

JOB_URL = "https://paddleocr.aistudio-app.com/api/v2/ocr/jobs"
TOKEN = "a9c1713fbd18f2f1c066fd6cbe3cbe5e28e87017"
MODEL = "PaddleOCR-VL-1.6"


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
            raise TimeoutError("超时")
        time.sleep(2)
    raw = urllib.request.urlopen(st["resultUrl"]["jsonUrl"], timeout=180).read()
    d = json.loads(raw.decode("utf-8").strip().splitlines()[0])["result"]
    return d["layoutParsingResults"][0]["prunedResult"], time.time() - t0


def main():
    headers = {"Authorization": f"bearer {TOKEN}"}
    cases = [
        ("008 +mergeLayoutBlocks=False", "008.jpg",
         dict(BASE, mergeLayoutBlocks=False, useOcrForImageBlock=True)),
        ("001 +mergeLayoutBlocks=False", "001.jpg",
         dict(BASE, mergeLayoutBlocks=False, useOcrForImageBlock=True)),
        ("001 +useLayoutDetection=False", "001.jpg",
         dict(BASE, useLayoutDetection=False, useOcrForImageBlock=True)),
        ("008 +useLayoutDetection=False", "008.jpg",
         dict(BASE, useLayoutDetection=False, useOcrForImageBlock=True)),
    ]
    only = sys.argv[1] if len(sys.argv) > 1 else None
    for tag, name, opt in cases:
        if only and only not in tag:
            continue
        try:
            pr, cost = read_page(CH / name, headers, opt)
        except Exception as e:  # noqa: BLE001
            print(f"\n[{tag}] 失败: {type(e).__name__}: {e}")
            continue
        show(tag, pr, cost)
        keys = list(pr)
        print("   prunedResult 键:", keys)
        for k in keys:
            v = pr[k]
            if isinstance(v, list) and v and isinstance(v[0], dict):
                print(f"   {k}[0] 键:", list(v[0]))
            elif isinstance(v, dict):
                print(f"   {k} 键:", list(v))


if __name__ == "__main__":
    main()
