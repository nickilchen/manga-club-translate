import sys, tempfile
from pathlib import Path
sys.path.insert(0, r"D:/workbuddy/club-download")
import manga18_translate as T
from PIL import Image, ImageDraw, ImageChops

fonts = T.FontBook(T.find_cjk_font())
im = Image.new("RGB", (600, 480), (247, 245, 240))
dr = ImageDraw.Draw(im)
for i in range(0, 600, 7):
    dr.line((i, 0, i - 200, 480), fill=(226, 222, 214), width=2)
dr.text((200, 190), "BANG!!", fill=(18, 18, 18), font=fonts.get(62))

box = (195, 180, 352, 268)
full = (195, 180, 420, 268)


def dark(img):
    return img.convert("L").point(lambda v: 255 if v < 96 else 0)


before = sum(1 for v in dark(im).crop(full).tobytes() if v)
print("before_dark:", before)

probe = im.copy()
hit = T._try_erase(probe, box, T.RenderOptions(), lambda m: print("   LOG", m))
print("hit:", hit)
after = dark(probe).crop(full)
print("after_dark:", sum(1 for v in after.tobytes() if v))
print("剩余暗像素包围盒:", after.getbbox())

# 看看剩余的是什么区域
bb = after.getbbox()
if bb:
    print("剩余区域:", bb, "尺寸", bb[2] - bb[0], bb[3] - bb[1])
