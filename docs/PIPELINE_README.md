# 一键汉化：选漫画 → 选话 → 出成品

给 `club-download-src` 加的一层「成品流水线」。原来要「搜 → 读目录 → 勾章节 → 下载 →
再点翻译 → 自己去各章 `_zh/` 里翻图」，现在一句话：

```bash
python manga_pipeline.py run https://manga18.club/manhwa/secret-class --chapters 3-8
```

跑完在 `downloads/secret-class/中文版/` 里就是能直接丢进阅读器的 CBZ（单话 + 合集）。

翻译用的是 **[manga-ocr](https://github.com/nickilchen/manga-ocr)** 那个本地服务：
PP-OCRv5 识别 + OPUS-MT / NLLB 离线翻译 + 气泡擦除回填。**零密钥、零费用、图片不出本机**。

---

## 1. 它到底新增了什么

| 原来的做法 | 现在 |
|---|---|
| 搜索框里敲关键词，结果只在本次会话里 | `search` / `browse` 拿列表，`chapters` 单独看话目录 |
| 章节列表里手点勾选，勾完才能下一步 | 勾选**或者**直接写 `--chapters 3-8,12` |
| 下载和翻译是两个按钮，产物散在各章 | 一个动作跑完：下载 → 识别 → 翻译 → 嵌字 → 打包 |
| 中文图在 `Chapter N/_zh/`，要一话一话点开 | 成品收进 `中文版/`：单话 CBZ + 整本合集 CBZ |
| 翻译要么花钱（视觉模型），要么要装 RapidOCR / Umi-OCR | 多一条 `--engine local`：接本机 manga-ocr 服务，不要密钥 |
| 跑一半失败，得自己判断哪几话没成 | `汉化报告.json` 里逐话记页数/条数/失败原因 |

**没有改任何既有行为**：`manga18_dl.py` / `manga18_gui.py` / `nhentai_dl.py` 的老用法、
老目录结构、老断点续传全部照旧。新引擎是**加**在 `--engine` 里的一个选项，
默认值仍然是 `vision`。

---

## 2. 装本地汉化服务（一次性，约 10 分钟）

服务不在这个仓库里，得单独拉：

```bash
git clone https://github.com/nickilchen/manga-ocr.git
cd manga-ocr
python3.11 -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python download_models.py            # 约 2.8GB，国内建议先 export HF_ENDPOINT=https://hf-mirror.com
python app.py                        # 默认监听 0.0.0.0:8000
```

验证：

```bash
curl http://127.0.0.1:8000/health     # 返回 {"status":"ok", ...} 就对了
```

服务跑起来后**不要关**，本工具每次翻译都要连它。它只在本机监听，公网访问不到，
也不需要给它配密钥。

> 想更准：`python download_models.py --with-vlm` 再装 1.8GB 的漫画专用 VLM，
> 然后给本工具加 `--local-hq`（每页 2~3 分钟，CPU 上很慢，只适合精修几页）。

---

## 3. 三步上手

### 3.1 找漫画

```bash
python manga_pipeline.py search "secret class"      # 关键词
python manga_pipeline.py browse                     # 翻站点列表（不输关键词）
```

### 3.2 看有哪些话

```bash
python manga_pipeline.py chapters https://manga18.club/manhwa/secret-class
```

输出是从旧到新的话号 + 标题，直接照着写 `--chapters`。

### 3.3 出成品

```bash
# 第 3 到第 8 话，出单话 CBZ + 合集
python manga_pipeline.py run https://manga18.club/manhwa/secret-class --chapters 3-8 --out ./漫画

# 只挑零散的几话（含半话）
python manga_pipeline.py run secret-class --chapters 1,2,4.5,10-12

# 先看它打算干什么，不动网络
python manga_pipeline.py run secret-class --chapters 1-5 --dry-run
```

`--chapters` 的写法：`3-8` 区间、`12` 单话、`15-` 到最新、`1,3,5` 逗号分隔，
可混着写。**不填就是全部**（慎用，一本几百话）。

---

## 4. 产物长什么样

```
<输出目录>/<漫画名>/
├── Chapter 3/                      # 原图（--no-images 打完包会删）
│   ├── 001.jpg …
│   └── _zh/                        # 中文版散图（想单页看就翻这里）
├── Chapter 4/ …
├── 中文版/                          # ← 成品都在这
│   ├── Chapter 3.cbz               # 单话，页码 001/002/… 补零
│   ├── Chapter 4.cbz
│   └── secret-class 合集.cbz        # 选中各话按话号顺序合成一本
└── 汉化报告.json                    # 逐话页数 / 译文条数 / 失败原因 / 耗时
```

合集里的文件名是 `001-003.jpg`（**话序-页序**），不是 `Chapter 3/003.jpg`。
原因很实际：一部分阅读器只按文件名排序、会把目录层级拍平，拍平之后不同话的
`001.jpg` 会互相覆盖 —— 那是丢页，不是排序难看。

`ComicInfo.xml` 一起写进去了，Komga / Kavita / Mihon / Perfect Viewer 都能正确识别话号。

---

## 5. 命令行参数

只列常用的，`--help` 里有全部。

| 参数 | 说明 |
|---|---|
| `--chapters 3-8,12` | 选话（本节第 3 步） |
| `--out DIR` | 输出目录，默认 `./downloads` |
| `--engine local` | 汉化引擎，默认就是 `local`；也支持 `vision/ocr/paddle/ppocr/umi` |
| `--local-url URL` | 服务地址，默认 `http://127.0.0.1:8000`；可以指到局域网另一台机器 |
| `--local-hq` | 极致精度（VLM 逐气泡），慢很多 |
| `--local-render service` | 嵌字交给服务端做（它的气泡擦除是漫画向调的）；默认 `self` 用本项目的渲染 |
| `--tr-jobs N` | 翻译并发，默认 3。服务是单进程，开到 4 以上收益很小 |
| `--dl-jobs N` | 下载并发，默认 5 |
| `--no-cbz` / `--no-merge` | 不要单话 CBZ / 不要合集 |
| `--no-images` | 打完包删掉散图，只留 CBZ |
| `--overwrite` | 重下重翻（忽略缓存） |
| `--pages 1-5,8` | 一话里只翻某几页，适合试效果 |
| `--proxy http://127.0.0.1:7890` | 下载走代理 |
| `--cookie "cf_clearance=…"` | 站点要人机校验时带上浏览器里的 Cookie |
| `--dry-run` | 只列计划 |

### 环境体检

```bash
python manga_pipeline.py doctor
```

一次列出 Python / Pillow / 中文字体 / tkinter / 本地服务 的状态，缺哪个、怎么补。

---

## 6. 图形界面

### 6.1 统一界面（推荐）

```bash
python unified_gui.py        # 或双击 start_unified_gui.bat
```

第三个标签页 **「一键汉化 (选话出成品)」**：

1. 关键词搜索 / 看列表 / 直接粘地址 → 漫画列表里双击一本
2. 右边勾具体的话（默认勾最近 5 话），或在「或填范围」里写 `3-8,12`（**优先于勾选**）
3. 填输出目录 → 点「测一下」确认服务可用 → 点「一键汉化」

「测一下」不只是 ping `/health`，它会**真翻一页**（造一张测试图，走完识别→翻译→出图），
所以模型没下完、字体缺失这类问题当场就能看出来，不用等整章跑一半。

### 6.2 只开这一页

```bash
python manga_pipeline_gui.py      # 或双击 start_pipeline.bat
```

窗口更高，日志区更大，适合长期挂着跑。

---

## 7. 在 Python 里调用

```python
from manga_pipeline import Pipeline, PipelineOptions

p = Pipeline(PipelineOptions(out_dir="./漫画", engine="local"), log=print)

items = p.search("secret class")          # [{title, url, cover}, ...]
info = p.chapters(items[0]["url"])        # MangaInfo（title + chapters）
picked = p.pick(info, "3-8")              # 选话：写法和 --chapters 一样
rep = p.run(info, picked)                 # 下载 → 翻译 → 打包

print(rep.summary())                      # 2/2 话成功，12 页，34 条译文，合集：…
print(rep.merged_cbz)                     # 合集路径
```

`Pipeline(...)` 还接受 `on_progress(stage, done, total)` 和 `stop_flag()`，
GUI 就是靠这两个显示进度和「停止」的。

---

## 8. 常见问题

**连不上本地汉化服务**
先 `curl http://127.0.0.1:8000/health`。连不上就说明 `python app.py` 没起、
或者服务起在另一台机器上（那就用 `--local-url http://192.168.x.x:8000`）。
注意本工具**故意让本地服务绕开系统代理** —— 很多人开着全局梯子，`127.0.0.1`
被代理走就再也连不上了。

**站点返回 403 / 卡在人机验证**
manga18.club 挂在 Cloudflare 后面，`cf-mitigated: challenge` 就是它在拦。
脚本和无头浏览器都过不去，需要：① 在真实浏览器里过一次验证，从开发者工具里
复制 `cf_clearance` 等 Cookie，用 `--cookie "…"` 带上；② 或者让下载走你本地
那个已经过了验证的代理（`--proxy`）。这不是本工具的 bug，也不是能靠改 UA 解决的。

**日/韩漫翻译质量**
本地服务的翻译模型是 `opus-mt-en-zh`（英）和 `nllb-200-distilled-600M`（日/韩），
句子是**逐气泡**翻的，没有跨页上下文。要更强的上下文就换 `--engine vision`
配视觉大模型（要 API Key，按图计费）。

**嵌字把画面糊了**
默认 `--local-render self` 用的是本项目的擦除算法（只抹笔画、保留气泡轮廓）。
如果某几页效果不好，试 `--local-render service` 换服务端的渲染，两者算法不同，
哪张好看用哪张。也能用 `--pages` 只重跑那几页。

**一页要等很久**
标准模式单页通常 1~5 秒；`--local-hq` 是每气泡 2~4 秒，40 个气泡要 2~3 分钟，
**别对整本开 HQ**。先用 `--pages 1-3 --local-hq` 试几页看值不值。

**中断了怎么办**
再跑一模一样的命令。已下过的页跳过、已翻过的页走缓存（按图片内容哈希），
只补没完成的。

**内存吃满**
NLLB 加载后常驻 1~2GB，HQ 的 VLM 要 3~4GB。内存小就别开 `--local-hq`。

---

## 9. 这次改了哪些文件

| 文件 | 类型 | 说明 |
|---|---|---|
| `manga_ocr_bridge.py` | **新增** | manga-ocr 服务的客户端 + 引擎适配。手写 multipart，仍然零第三方依赖 |
| `manga_pipeline.py` | **新增** | 流水线：选漫画 / 选话 / 下载 → 翻译 → 打包，含 CLI 与 `doctor` |
| `manga_pipeline_gui.py` | **新增** | 「一键汉化」界面（`PipelineTab`），可独立跑也可嵌进统一界面 |
| `test_pipeline.py` | **新增** | 21 项端到端测试（假站点 + 假服务，不需要联网） |
| `manga18_translate.py` | 修改 | 新增 `local` 引擎：`TranslateOptions.local_*`、`_local_engine`、`_ask_page_local`、缓存键分支、服务端出图路径；自检从 87 项加到 94 项 |
| `manga18_dl.py` | 修改 | `--engine local` + `--local-*` 参数组 + `--probe-local` |
| `unified_gui.py` | 修改 | 新增第三个标签页，关窗时一并存配置 |
| `README.md` | 修改 | 顶部加一节入口，指向本文 |

原有 87 项翻译自检、下载器自检、以及 `manga18_gui` / `unified_gui` 的老路径全部照常通过。
