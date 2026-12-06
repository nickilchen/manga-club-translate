# 漫画 OCR 翻译与汉化服务

面向**英 / 日 / 韩漫画**的离线 OCR + 翻译 + 汉化出图服务。自动识别语种、定位气泡、聚合整句、翻译为中文，并可把中文回填到原图。

- OCR：**PP-OCRv5**（中英日统一 server 模型 + 韩文专用模型），ONNX Runtime，纯 CPU 可跑
- 翻译：英文走 **OPUS-MT**，日 / 韩走 **NLLB-200**，全部本地推理
- 汉化：白色区域自动定位气泡 → 擦除原文 → 自适应字号回填中文，保留彩色拟声词与旁白
- 极致精度：可选 **PaddleOCR-VL-For-Manga** 漫画专用视觉模型，逐气泡重新识别
- 长图：按高度切块识别并去重，支持手机长截图

> 项目默认只提供单用户 Web 界面，**没有鉴权**。如需公网部署，请放在带认证的反代之后。

---

## 功能一览

| 能力 | 说明 |
|---|---|
| 多语种 OCR | 英文、日文、韩文、中文自动检测 |
| 气泡聚合 | 同一气泡内的多行文字合并为整句，避免逐行直译 |
| 离线翻译 | 英 → 中：OPUS-MT；日 / 韩 → 中：NLLB-200 |
| 英文大小写恢复 | 针对漫画全大写 OCR 结果做 `smart_case`，显著改善翻译质量 |
| 长图支持 | 自动切块 + 去重，避免整图缩放导致小字丢失 |
| 汉化出图 | 返回 JPEG，可直接下载；预览默认收起，不占页面 |
| 极致精度模式 | PP-OCR 定位 + VLM 逐气泡精识别，异步任务 + 进度轮询 |
| REST API | 标准识别、汉化图下载、HQ 提交与轮询 |

---

## 目录结构

```text
ocr-cloud/
├── app.py                 # FastAPI 服务、Web UI、标准/HQ 流程
├── ocr_multilang.py       # 多语种 OCR 引擎封装与语种检测
├── translator.py          # OPUS-MT / NLLB 离线翻译
├── hanify.py              # 气泡定位、擦除、中文回填
├── vl_worker.py           # VLM 精识别子进程
├── download_models.py     # 模型下载脚本
├── requirements.txt       # Python 依赖
├── .gitignore             # 排除模型、虚拟环境、上传产物
└── models/                # 模型权重（不入库，单独下载）
    ├── v5_server/         # 中英日统一识别模型
    ├── v5_korean/         # 韩文识别模型
    ├── opus-mt-en-zh/     # 英文翻译
    ├── nllb-200-distilled-600M/  # 日 / 韩翻译
    └── vl_manga/          # 极致精度 VLM（可选，约 1.8GB）
```

---

## 环境要求

| 项目 | 建议配置 |
|---|---|
| 系统 | Linux x86_64（Ubuntu 22.04 已验证） |
| Python | 3.10 / 3.11 |
| 内存 | 标准模式 4GB+；极致精度 8GB+ |
| 磁盘 | 依赖约 1GB，模型约 4.6GB（含 VLM） |
| 加速 | 纯 CPU 即可；GPU 不是必需 |
| 网络 | 首次下载模型需要访问 HuggingFace；运行阶段完全离线 |

---

## 快速开始

### 1. 安装依赖

```bash
cd ocr-cloud
python3.11 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
pip install huggingface_hub
```

PyTorch 建议安装 CPU 版本以减小体积；如默认源安装过慢，可参考 [PyTorch 官方安装命令](https://pytorch.org/get-started/locally/)。

### 2. 下载模型

```bash
# OCR + 英/日/韩翻译模型，约 2.8GB
python download_models.py

# 如需极致精度模式，额外下载 VLM（再 +1.8GB）
python download_models.py --with-vlm
```

国内网络可尝试 HuggingFace 镜像：

```bash
export HF_ENDPOINT=https://hf-mirror.com
python download_models.py --with-vlm
```

脚本会把 PP-OCRv5 模型安装到 `models/v5_server/` 与 `models/v5_korean/`，其余模型保持 HF 仓库目录结构。已存在的模型会跳过；需要重下时删除对应目录后再运行。

### 3. 启动服务

```bash
python app.py
```

默认监听 `0.0.0.0:8000`。浏览器打开：

```text
http://localhost:8000
```

自定义端口：

```bash
PORT=8080 python app.py
```

### 4. 验证

```bash
curl http://localhost:8000/health
```

返回 `status: ok` 即表示服务已启动。OCR 与翻译模型采用**懒加载**，首次识别会慢一些。

---

## 极致精度模式（可选）

HQ 模式会先用 PP-OCR 定位气泡，再逐气泡调用 `PaddleOCR-VL-For-Manga` 重新识别，最后翻译并汉化。CPU 上每个气泡约 2~4 秒，40 个气泡通常需要 2~3 分钟。

为了避免依赖冲突，VLM 使用独立的 `.vlvenv`：

```bash
# 1. 创建独立环境
python3.11 -m venv .vlvenv
source .vlvenv/bin/activate
pip install --upgrade pip
pip install torch transformers==4.57.1 pillow sentencepiece
deactivate

# 2. 下载 VLM 模型
python download_models.py --with-vlm
```

然后正常启动 `python app.py`，点击页面上的「极致精度」即可。若 `.vlvenv` 或 `models/vl_manga` 缺失，标准模式不受影响，HQ 模式会返回明确错误。

> VLM 权重约 1.8GB，加载后常驻内存约 3~4GB。内存较小的机器建议只使用标准模式。

---

## 使用方式

### Web 页面

1. 点击或拖拽上传 JPG / PNG / WEBP，支持长图
2. 选择「识别并翻译」或「极致精度」
3. 查看逐气泡译文；汉化图默认收起，点「预览」展开，或直接「下载」
4. 点「清空」可一键回到初始状态

### 标准识别 API

```bash
curl -F 'file=@comic.jpg' \
  'http://localhost:8000/ocr?render=1' \
  -o result.json
```

`render=1` 会额外返回 `image_base64`（JPEG）。主要响应字段：

| 字段 | 含义 |
|---|---|
| `success` | 是否成功 |
| `lang` | 检测语种：`en` / `ja` / `ko` / `zh` |
| `bubble_count` | 聚合后的气泡数 |
| `text` | 识别原文，按气泡换行 |
| `translated` | 中文译文，按气泡换行 |
| `bubbles[]` | 每个气泡的 `box`、`text`、`translated`、`score` |
| `image_base64` | 汉化图 base64（仅 `render=1`） |
| `render_stat` | 回填统计（仅 `render=1`） |
| `elapsed` | 总耗时（秒） |

### 直接下载汉化图

```bash
curl -F 'file=@comic.jpg' \
  'http://localhost:8000/ocr/hanify' \
  -o hanified.jpg
```

### 极致精度 API

提交任务：

```bash
curl -F 'file=@comic.jpg' \
  'http://localhost:8000/ocr/hq?render=1'
```

返回：

```json
{"task_id": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"}
```

轮询结果：

```bash
curl 'http://localhost:8000/ocr/hq/<task_id>'
```

处理中：

```json
{"status": "running", "stage": "VLM 精识别", "done": 12, "total": 40}
```

完成后 `status` 变为 `done`，结果位于 `result` 字段，结构与标准识别一致。

---

## 实现说明

### 识别与语种检测

- 中英日共用 PP-OCRv5 server 识别模型，韩文使用独立模型
- 语种检测会对图像顶部和中部采样，统计假名 / 谚文 / 汉字 / 拉丁字母，避免“汉字很多”的日文被误判成中文
- 长图按高度切块识别，重叠区域去重，降低整图缩放造成的小字丢失

### 翻译

- 英文：`Helsinki-NLP/opus-mt-en-zh`
- 日文 / 韩文：`facebook/nllb-200-distilled-600M`
- 日文语言码 `jpn_Jpan`，韩文 `kor_Hang`，目标语言 `zho_Hans`
- 漫画 OCR 常输出全大写，直接翻译会明显劣化；`smart_case` 会先恢复句首大写、缩写和常见代词
- 模型缺失或推理失败时自动回退为原文，不会中断服务

### 汉化渲染

1. 在气泡框内提取近白色区域，使用 flood fill 找到实际气泡轮廓
2. 擦除气泡内的深色文字
3. 根据气泡尺寸和译文长度自适应选择中文字号
4. 保留气泡外的彩色拟声词和旁白

### 极致精度择优

VLM 与 PP-OCR 的结果会逐气泡比较。若 VLM 把英文 / 韩文粘成超过 12 字母的长 token、明显漏字或长度异常，则回退 PP-OCR 结果。

---

## 部署建议

- 用 `uvicorn` 或进程管理器运行，例如：

  ```bash
  uvicorn app:app --host 0.0.0.0 --port 8000 --workers 1
  ```

- 服务内部维护 HQ 任务状态和懒加载模型，**不要使用多 worker**，否则任务状态不共享、模型会重复加载
- 公网部署请加认证反代（如 Nginx + Basic Auth、OAuth2 Proxy），并限制上传大小
- `uploads/` 会保存最近上传，生产环境请定期清理
- 只处理你有权使用的图片

---

## 性能参考

以下为 5 核 CPU、8GB 内存机器上的参考值，实际取决于图片尺寸和气泡数量：

| 模式 | 耗时 |
|---|---|
| 标准识别 + 翻译 | 通常 1~5 秒 |
| HQ 模型加载 | 约 10~30 秒 |
| HQ 单气泡 | 约 2~4 秒 |
| HQ 40 气泡整页 | 约 2~3 分钟 |

---

## 模型来源与许可证

| 模型 | 来源 | 用途 |
|---|---|---|
| PP-OCRv5 ONNX | [PaddleOCR](https://github.com/PaddlePaddle/PaddleOCR) / [monkt/paddleocr-onnx](https://huggingface.co/monkt/paddleocr-onnx) | OCR |
| RapidOCR | [RapidAI/RapidOCR](https://github.com/RapidAI/RapidOCR) | ONNX 推理封装 |
| OPUS-MT en-zh | [Helsinki-NLP/opus-mt-en-zh](https://huggingface.co/Helsinki-NLP/opus-mt-en-zh) | 英译中 |
| NLLB-200 distilled 600M | [facebook/nllb-200-distilled-600M](https://huggingface.co/facebook/nllb-200-distilled-600M) | 日 / 韩译中 |
| PaddleOCR-VL-For-Manga | [jzhang533/PaddleOCR-VL-For-Manga](https://huggingface.co/jzhang533/PaddleOCR-VL-For-Manga) | HQ 精识别 |

各模型许可证以其模型卡为准。NLLB 与部分 OPUS-MT 模型带非商业限制，**商用前请逐项核对**。本仓库代码与模型许可证相互独立。

---

## 常见问题

**识别不到文字 / 小字丢失**  
优先使用原图，不要二次截图或压缩；长图会自动切块。如果气泡过小，可尝试极致精度模式。

**日文被识别成中文**  
语种检测依赖假名证据；全汉字、无假名的日文片段可能误判。中英日统一识别模型本身仍可识别部分日文汉字。

**英文翻译质量差**  
项目已针对全大写做 `smart_case`。若原文本身 OCR 错误较多，建议先用 HQ 模式改善识别。

**HQ 模式报错**  
检查 `.vlvenv/bin/python` 是否存在、`transformers` 是否为 4.57.1、`models/vl_manga` 是否完整。标准模式不依赖这些文件。

**内存不足**  
关闭 HQ 模式或增加内存。NLLB 与 VLM 都是大模型，加载后会常驻内存。

**模型下载慢 / 失败**  
设置 `HF_ENDPOINT=https://hf-mirror.com` 后重试，或使用代理。`snapshot_download` 支持断点续传。

---

## 致谢

感谢 PaddleOCR、RapidOCR、Helsinki-NLP、Meta AI 以及 `PaddleOCR-VL-For-Manga` 的作者们。
