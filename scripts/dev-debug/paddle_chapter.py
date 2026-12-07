# -*- coding: utf-8 -*-
"""整章扫描：PaddleOCR-VL 返回的区域框到底能不能用。

对 27 页逐页调用，记录：块数 / 标签 / 框尺寸 / 文本长度 / 耗时，
并标出「框明显大于文字」的可疑块（这类框拿去抹字会糊掉画面）。
"""
import json
import re
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from paddle_opt import BASE, CH, get_json, post_multipart  # noqa: E402
from PIL import Image  # noqa: E402

JOB_URL = "https://paddleocr.aistudio-app.com/api/v2/ocr/jobs"
TOKEN = "a9c1713fbd18f2f1c066fd6cbe3cbe5e28e87017"
MODEL = "PaddleOCR-VL-1.6"
OUT = Path(__file__).resolve().parent / "paddle_ch317.json"


def read_page(path, headers, optional):
    fields = {"model": MODEL, "optionalPayload": json.dumps(optional)}
    boundary = "----paddleprobe7f3a1b"
    body = bytearray()
    for k, v in fields.items():
        body += f"--{boundary}\r\n".encode()
        body += f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode()
        body += f"{v}\r\n".encode()
    body += f"--{boundary}\r\n".encode()
    body += (f'Content-Disposition: form-data; name="file"; '
             f'filename="{path.name}"\r\n').encode()
    body += b"Content-Type: application/octet-stream\r\n\r\n"
    body += path.read_bytes()
    body += f"\r\n--{boundary}--\r\n".encode()
    h = dict(headers)
    h["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    req = urllib.request.Request(JOB_URL, data=bytes(body), headers=h, method="POST")
    with urllib.request.urlopen(req, timeout=120) as r:
        job = json.loads(r.read().decode("utf-8"))["data"]["jobId"]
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
    opt = dict(BASE, useOcrForImageBlock=True)
    files = sorted(CH.glob("*.jpg"))
    store = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {}

    for f in files:
        if f.name in store:
            continue
        try:
            pr, cost = read_page(f, headers, opt)
        except Exception as e:  # noqa: BLE001
            print(f"{f.name} 失败: {type(e).__name__}: {e}")
            continue
        store[f.name] = {"cost": round(cost, 1), "w": pr["width"], "h": pr["height"],
                         "blocks": [{"label": b["block_label"],
                                     "box": [round(v) for v in b["block_bbox"]],
                                     "text": b["block_content"]}
                                    for b in pr.get("parsing_res_list") or []]}
        OUT.write_text(json.dumps(store, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        nb = len(store[f.name]["blocks"])
        print(f"{f.name}  {nb} 块  {cost:.1f}s")

    print("\n" + "=" * 78)
    tot = 0
    slow = []
    for name, d in store.items():
        if d["cost"] > 30:
            slow.append((d["cost"], name))
        tot += len(d["blocks"])
    print(f"共 {len(store)} 页，{tot} 块；耗时 >30s 的页: {slow}")

    print("\n--- 块尺寸分布（判断框紧不紧）---")
    for name, d in store.items():
        print(f"\n{name} ({d['w']}x{d['h']}, {d['cost']}s)")
        for b in d["blocks"]:
            x0, y0, x1, y1 = b["box"]
            area = (x1 - x0) * (y1 - y0)
            txt = b["text"].replace("\n", "\\n")
            n_line = b["text"].count("\n") + 1
            # 单行字高估计：框高 / 行数
            ph = (y1 - y0) / max(1, n_line)
            flag = ""
            if b["label"] not in ("text",):
                flag += " [非text]"
            if ph > 160:
                flag += " [行高大]"
            print(f"  {b['label']:<16} {x1 - x0:4d}x{y1 - y0:<4d} "
                  f"行高≈{ph:3.0f} {b['text'][:48]!r}{flag}")


if __name__ == "__main__":
    main()
