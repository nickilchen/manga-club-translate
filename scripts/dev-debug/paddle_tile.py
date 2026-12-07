# -*- coding: utf-8 -*-
"""对照实验 3：切片能否让区域框变紧。

008 页整页送进去时，版面分析把中间那块 720x2018 的面板整体判成 image，
里面的 "Feels good!" 和 "LET ME SHOOT ONE LOAD FIRST...!" 就拿不到各自的框。
切成小片送进去，detector 看到的上下文变少，区域框可能会收拢到文字附近。
"""
import json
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
TMP = Path(__file__).resolve().parent / "tiles"


def read_image_file(path, headers, optional, name="t.png"):
    boundary = "----paddleprobe7f3a1b"
    body = bytearray()
    fields = {"model": MODEL, "optionalPayload": json.dumps(optional)}
    for k, v in fields.items():
        body += f"--{boundary}\r\n".encode()
        body += f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode()
        body += f"{v}\r\n".encode()
    body += f"--{boundary}\r\n".encode()
    body += (f'Content-Disposition: form-data; name="file"; '
             f'filename="{name}"\r\n').encode()
    body += b"Content-Type: application/octet-stream\r\n\r\n"
    body += path.read_bytes()
    body += f"\r\n--{boundary}--\r\n".encode()
    h = dict(headers)
    h["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    req = urllib.request.Request(JOB_URL, data=bytes(body), headers=h, method="POST")
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read().decode("utf-8"))


def run(path, headers, optional, name):
    r = read_image_file(path, headers, optional, name)
    job = r["data"]["jobId"]
    t0 = time.time()
    while True:
        st = get_json(f"{JOB_URL}/{job}", headers)["data"]
        if st.get("state") == "done":
            break
        if st.get("state") == "failed":
            raise RuntimeError(st.get("errorMsg"))
        time.sleep(2)
    raw = urllib.request.urlopen(st["resultUrl"]["jsonUrl"], timeout=180).read()
    d = json.loads(raw.decode("utf-8").strip().splitlines()[0])["result"]
    return d["layoutParsingResults"][0]["prunedResult"], time.time() - t0


def main():
    headers = {"Authorization": f"bearer {TOKEN}"}
    name = sys.argv[1] if len(sys.argv) > 1 else "008.jpg"
    tile_h = int(sys.argv[2]) if len(sys.argv) > 2 else 700
    overlap = int(sys.argv[3]) if len(sys.argv) > 3 else 100
    TMP.mkdir(exist_ok=True)

    src = CH / name
    with Image.open(src) as im:
        im = im.convert("RGB")
        w, h = im.size
        y = 0
        idx = 0
        while y < h:
            y1 = min(h, y + tile_h)
            tile = im.crop((0, y, w, y1))
            p = TMP / f"t{idx}.jpg"
            tile.save(p, quality=95)
            try:
                pr, cost = run(p, headers, dict(BASE, useOcrForImageBlock=True),
                               f"t{idx}.jpg")
            except Exception as e:  # noqa: BLE001
                print(f"  片{idx} y={y} 失败 {e}")
                idx += 1
                y += tile_h - overlap
                continue
            blocks = pr.get("parsing_res_list") or []
            print(f"\n片{idx} y={y}..{y1} ({w}x{y1 - y})  {len(blocks)} 块 {cost:.1f}s")
            for b in blocks:
                x0, yy0, x1, yy1 = b["block_bbox"]
                txt = b["block_content"].replace("\n", "\\n")
                print(f"   {b['block_label']:<6} y+{round(yy0):4d}..{round(yy1):4d} "
                      f"({x1 - x0:4.0f}x{yy1 - yy0:4.0f}) {txt[:60]!r}")
            idx += 1
            y += tile_h - overlap
            if y1 >= h:
                break


if __name__ == "__main__":
    main()
