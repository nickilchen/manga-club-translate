import sys, tempfile
from pathlib import Path
sys.path.insert(0, r"D:/workbuddy/club-download")
import manga18_translate as T
from PIL import Image, ImageDraw, ImageChops, ImageFilter

fonts = T.FontBook(T.find_cjk_font())
im = Image.new("RGB", (600, 480), (247, 245, 240))
dr = ImageDraw.Draw(im)
for i in range(0, 600, 7):
    dr.line((i, 0, i - 200, 480), fill=(226, 222, 214), width=2)
dr.text((200, 190), "BANG!!", fill=(18, 18, 18), font=fonts.get(62))

w, h = im.size
bg = (248, 248, 248)          # 与日志一致
thresh = 64
diff = ImageChops.difference(im, Image.new("RGB", (w, h), bg))
r, g, b = diff.split()
mx = ImageChops.lighter(ImageChops.lighter(r, g), b)
blocked = T._seal_blocker(mx.point(lambda v: 255 if v >= thresh else 0), 3)
bg_img = ImageChops.invert(blocked)
nonbg = ImageChops.invert(bg_img)

box = (195, 180, 352, 268)
area = float(157 * 88)
win = (54, 101, 493, 347)
bx0, by0, bx1, by1 = box
gap = max(6, min(24, int(min(157, 88) * 0.15)))
print("gap =", gap)

nb = T._seed_strokes(nonbg, w, h, box, win)
print("种子后 marks =", nb.count(128), "bbox =", T._marks_bbox(nb, w, h))

max_piece = max(300, int(area * 0.25))
cap_total = int(area * 6)

# ---- 复刻 absorb，带打印 ----
wx0, wy0, wx1, wy1 = win
ww, wh = wx1 - wx0, wy1 - wy0
sides = ["L", "T", "R", "B"]
nonbg_img = Image.frombytes("L", (ww, wh), nonbg.crop(win).tobytes())

for rd in range(6):
    bb = T._marks_bbox(nb, w, h)
    print(f"round {rd}: marks={nb.count(128)} bbox={bb}")
    win_buf = bytearray(ww * wh)
    for y in range(wh):
        s = (wy0 + y) * w + wx0
        win_buf[y * ww:(y + 1) * ww] = nb[s:s + ww]
    mk = Image.frombytes("L", (ww, wh), bytes(win_buf)).point(lambda v: 255 if v == 128 else 0)
    band = ImageChops.subtract(mk.filter(ImageFilter.MaxFilter(2 * gap + 1)), mk)
    todo = ImageChops.multiply(band, nonbg_img)
    print("    band 非零 =", sum(1 for v in band.tobytes() if v),
          " todo 非零 =", sum(1 for v in todo.tobytes() if v))
    if not any(todo.tobytes()):
        break
    xs = [i % ww for i, v in enumerate(todo.tobytes()) if v]
    ys = [i // ww for i, v in enumerate(todo.tobytes()) if v]
    print("    todo bbox(win) =", min(xs), min(ys), max(xs), max(ys))

    dead = bytearray(ww * wh)
    grown = False
    total = sum(1 for v in win_buf if v == 128)
    hits = 0
    for i, v in enumerate(todo.tobytes()):
        if not v or dead[i]:
            continue
        x, y = i % ww, i // ww
        if win_buf[y * ww + x] != 255:
            continue
        trial = bytearray(win_buf)
        got = T._flood_scanline(trial, ww, wh, x, y, 1, 0)
        if got <= 0:
            continue
        edge = T._touches_win_edge(trial, ww, wh, sides)
        if got > max_piece or total + got > cap_total or edge:
            for j, u in enumerate(trial):
                if u == 128:
                    dead[j] = 1
            if hits < 4:
                print(f"    ✗ got={got} edge={edge} max_piece={max_piece} at abs=({wx0 + x},{wy0 + y})")
            hits += 1
            continue
        win_buf = trial
        total += got
        grown = True
    for y in range(wh):
        s = (wy0 + y) * w + wx0
        nb[s:s + ww] = win_buf[y * ww:(y + 1) * ww]
    if not grown:
        print("    没长")
        break
print("最终 marks =", nb.count(128), "bbox =", T._marks_bbox(nb, w, h))
