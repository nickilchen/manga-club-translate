# -*- coding: utf-8 -*-
"""漫画汉化渲染：气泡检测 + 擦除原文 + 中文回填。
从 OCR 得到的气泡框出发，flood-fill 找白色气泡内部，
擦除英文后把中文译文自适应排版回填进去。
"""
import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

FONT_PATH = "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"


def _white_mask(bgr, gray):
    b, g, r = [bgr[:, :, i].astype(int) for i in range(3)]
    mx = np.maximum.reduce([b, g, r]); mn = np.minimum.reduce([b, g, r])
    return ((gray > 185) & (mx - mn < 32)).astype(np.uint8)


def find_bubble_region(img_bgr, gray, box):
    """从文字框找所属白色气泡内部区域，返回全局 bbox 或 None。"""
    H, W = gray.shape
    x0, y0 = box[0]; x1, y1 = box[1]
    x0, y0, x1, y1 = int(x0), int(y0), int(x1), int(y1)
    cx, cy = (x0+x1)//2, (y0+y1)//2
    pad = 140
    rx0, ry0 = max(0, x0-pad), max(0, y0-pad)
    rx1, ry1 = min(W, x1+pad), min(H, y1+pad)
    roi_gray = gray[ry0:ry1, rx0:rx1]
    wm = _white_mask(img_bgr[ry0:ry1, rx0:rx1], roi_gray)
    # 找白色种子点（文字框中心附近）
    lc_x, lc_y = cx-rx0, cy-ry0
    seeds = [(lc_x, lc_y)]
    for dy in range(-int((y1-y0)*0.6), int((y1-y0)*0.6)+1, 6):
        seeds += [(lc_x, lc_y+dy), (max(0,lc_x-10), lc_y+dy), (min(wm.shape[1]-1,lc_x+10), lc_y+dy)]
    seed = None
    for sx, sy in seeds:
        if 0 <= sx < wm.shape[1] and 0 <= sy < wm.shape[0] and wm[sy, sx]:
            seed = (sx, sy); break
    if seed is None:
        return None
    wf = wm.copy()
    cv2.floodFill(wf, None, seed, 2)
    region = (wf == 2).astype(np.uint8)
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (11, 11))
    region = cv2.morphologyEx(region, cv2.MORPH_CLOSE, k)
    # 限制在文字框附近，防止连到相邻大白区
    px = int((x1-x0)*0.5) + 22
    py = int((y1-y0)*0.5) + 22
    lx0, ly0 = max(0, x0-rx0-px), max(0, y0-ry0-py)
    lx1, ly1 = min(wm.shape[1], x1-rx0+px), min(wm.shape[0], y1-ry0+py)
    lim = np.zeros_like(region); lim[ly0:ly1, lx0:lx1] = 1
    region = region * lim
    ys, xs = np.where(region)
    if len(xs) < 120:
        return None
    return (int(xs.min()+rx0), int(ys.min()+ry0), int(xs.max()+rx0), int(ys.max()+ry0))


def _wrap(text, font, draw, max_w):
    lines, cur = [], ""
    for ch in text:
        t = cur + ch
        if draw.textlength(t, font=font) > max_w and cur:
            lines.append(cur); cur = ch
        else:
            cur = t
    if cur: lines.append(cur)
    return lines


def hanify_image(img_bgr, bubbles, min_expand=14):
    """把 bubbles 里的译文回填到图上，返回 (PIL图, 统计)。
    min_expand: 气泡比文字框至少外扩这么多像素才认为是真气泡（否则视为画面拟声词，跳过）。
    """
    gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY)
    H, W = gray.shape
    pil = Image.fromarray(cv2.cvtColor(img_bgr, cv2.COLOR_BGR2RGB))
    draw = ImageDraw.Draw(pil)
    done = skipped = 0
    for b in bubbles:
        box = b.get('box')
        zh = b.get('translated') or b.get('text')
        if not box or not zh:
            skipped += 1; continue
        x0, y0 = box[0]; x1, y1 = box[1]
        x0, y0, x1, y1 = int(x0), int(y0), int(x1), int(y1)
        bbox = find_bubble_region(img_bgr, gray, box)
        if bbox is None:
            skipped += 1; continue
        bx0, by0, bx1, by1 = bbox
        # 拟声词判断1：气泡没有明显比文字框大 → 画面艺术字，跳过（避免白块）
        if (bx1-bx0) < (x1-x0)+min_expand and (by1-by0) < (y1-y0)+min_expand:
            skipped += 1; continue
        # 拟声词判断2：文字笔画是彩色的（斜体艺术字压在画面上），跳过
        roi_bgr = img_bgr[y0:y1, x0:x1].reshape(-1, 3).astype(int)
        dark = roi_bgr[roi_bgr.mean(axis=1) < 150]
        # 几乎没有深色像素 → 白色/浅色艺术字（在深色背景上的拟声词），跳过
        if len(dark) < 25:
            skipped += 1; continue
        if len(dark) > 30:
            chroma = float((dark.max(axis=1) - dark.min(axis=1)).mean())
            redish = float(((dark[:, 2] - dark[:, 0]) > 30).mean())
            if chroma > 50 or redish > 0.6:
                skipped += 1; continue
        # 1) 擦除原文：填白文字框（略膨胀盖住黑字）
        p = 3
        draw.rectangle([x0-p, y0-p, x1+p, y1+p], fill=(255, 255, 255))
        # 2) 中文自适应排版
        avail_w = max(24, bx1-bx0-16)
        avail_h = max(24, by1-by0-14)
        best = None
        for size in range(34, 11, -1):
            font = ImageFont.truetype(FONT_PATH, size)
            lines = _wrap(zh, font, draw, avail_w)
            lh = size*1.16
            if len(lines)*lh <= avail_h:
                best = (font, lines, lh); break
        if best is None:
            font = ImageFont.truetype(FONT_PATH, 12)
            lines = _wrap(zh, font, draw, avail_w); lh = 14
            best = (font, lines, lh)
        font, lines, lh = best
        cx = (bx0+bx1)//2; cy = (by0+by1)//2
        ty = cy - len(lines)*lh/2
        for ln in lines:
            tw = draw.textlength(ln, font=font)
            draw.text((cx-tw/2, ty), ln, fill=(12, 12, 12), font=font)
            ty += lh
        done += 1
    return pil, {"rendered": done, "skipped": skipped}


if __name__ == "__main__":
    import json, sys
    d = json.load(open('/tmp/real_result.json'))
    img = cv2.imread('/workspace/ocr-cloud/uploads/latest.jpg')
    out, stat = hanify_image(img, d['bubbles'])
    print("统计:", stat)
    W, H = out.size
    n = 6
    for i in range(n):
        seg = out.crop((0, int(H*i/n), W, int(H*(i+1)/n)))
        seg.thumbnail((465, 2400))
        seg.save(f'/tmp/hani_seg{i}.png')
    print("分段预览已保存 /tmp/hani_seg*.png")
