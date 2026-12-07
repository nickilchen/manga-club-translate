# -*- coding: utf-8 -*-
"""PaddleOCR-VL 区域框可视化：判断 region 级 bbox 能不能直接当气泡框用。

挑的都是有代表性的页：
  001 普通页（含站点水印）
  003 上轮踩过「整宽灰底被涂白」的那页
  008 装饰性爆炸气泡（上轮被压平的）
  027 页尾
"""
import json
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from PIL import Image, ImageDraw  # noqa: E402

JOB_URL = "https://paddleocr.aistudio-app.com/api/v2/ocr/jobs"
TOKEN = "a9c1713fbd18f2f1c066fd6cbe3cbe5e28e87017"
MODEL = "PaddleOCR-VL-1.6"
CH = Path(r"C:/Users/wx/Downloads/Manga18/Secret Class/Chapter 317")
OUT = Path(__file__).resolve().parent / "ch317"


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


def read_page(path, headers, optional=None):
    fields = {"model": MODEL, "optionalPayload": json.dumps(optional or {
        "useDocOrientationClassify": False,
        "useDocUnwarping": False,
        "useChartRecognition": False})}
    r = post_multipart(JOB_URL, headers, fields, path)
    job = r["data"]["jobId"]
    while True:
        st = get_json(f"{JOB_URL}/{job}", headers)["data"]
        if st.get("state") == "done":
            break
        if st.get("state") == "failed":
            raise RuntimeError(st.get("errorMsg"))
        time.sleep(2)
    raw = urllib.request.urlopen(st["resultUrl"]["jsonUrl"], timeout=180).read()
    d = json.loads(raw.decode("utf-8").strip().splitlines()[0])["result"]
    return d["layoutParsingResults"][0]["prunedResult"]


def main():
    headers = {"Authorization": f"bearer {TOKEN}"}
    names = sys.argv[1:] or ["001.jpg", "003.jpg", "008.jpg", "027.jpg"]
    store = {}
    for n in names:
        t0 = time.time()
        pr = read_page(CH / n, headers)
        store[n] = pr
        cost = time.time() - t0
        blocks = pr["parsing_res_list"]
        print(f"\n=== {n}  {pr['width']}x{pr['height']}  "
              f"{len(blocks)} 块  {cost:.1f}s ===")
        for b in blocks:
            x0, y0, x1, y1 = [round(v) for v in b["block_bbox"]]
            txt = b["block_content"].replace("\n", "\\n")
            print(f"  {b['block_label']:<6} ({x0:4d},{y0:4d},{x1:4d},{y1:4d}) "
                  f"{x1 - x0:4d}x{y1 - y0:<4d} {txt[:70]!r}")

        im = Image.open(CH / n).convert("RGB")
        dr = ImageDraw.Draw(im)
        for i, b in enumerate(blocks):
            x0, y0, x1, y1 = b["block_bbox"]
            dr.rectangle((x0, y0, x1, y1), outline=(255, 0, 0), width=5)
            dr.text((x0 + 8, y0 + 8), str(i), fill=(0, 0, 255))
        im.save(OUT / f"paddle_{n}", quality=88)

    (Path(__file__).resolve().parent / "paddle_boxes.json").write_text(
        json.dumps(store, ensure_ascii=False), encoding="utf-8")
    print("\n标注图已存到 debug/ch317/paddle_*.jpg")


if __name__ == "__main__":
    main()
