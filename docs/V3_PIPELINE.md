# v3.2 整页流水线（engine=v3）

把 v3.2 韩漫翻译方案（纯 CPU、7 阶段）接进站点后的使用说明。选 `engine=v3` 时，
检测 / 行分割 / OCR 走 v3 流水线的专用模型，翻译复用站点已有的翻译链
（LLM / NLLB / 免费接口 / Tri-1.8B），擦除与排版默认也用流水线自己的
**字形级 mask + LaMa 补背景 + Noto 排版**。

## 和内置引擎的区别

| | 内置 `localmt` / `llm` | `v3` |
|---|---|---|
| 布局检测 | 整页 OCR 再聚合气泡 | **RT-DETR-v2 int8**，整图 + 纵向滑窗，分 `bubble` / `text_bubble` / `text_free` |
| 气泡内切行 | 靠框间距聚合 | **DBNet（manga_det_v0.2）** 切行，横排按中线、竖排旋转 90° |
| 识别 | RapidOCR（多语种） | 气泡内 **Qota-OCR**（韩文专用 CTC）；气泡外 **Manga-ft v1.1** VLM（可选，缺了回退 Qota） |
| 擦除 | 整框底色/笔画擦除 | **字形级 mask**：墨迹 mask + TELEA；`text_free` 用 **SAM ViT-B** 多 prompt 分割 + 颜色合并，再用 **LaMa** 补背景（均可在缺模型时自动降级） |
| 排版 | 本项目渲染器 | 流水线自带 Noto Sans CJK 自适应字号/换行/描边（也可 `v3_render=self` 换回本项目渲染器）；内部按 2x 精度处理，成品默认缩回原图尺寸 |
| 语种 | 多语种 | **韩文 → 中文**（Qota 只认韩文；非韩文/混合页会自动回退常规多语种引擎） |

## 模型

模型目录默认 `<repo>/src/models/v3`，可用 `MANGA_V3_MODEL_DIR` 覆盖。
核心三个必需（约 73 MB），其余可选，缺了自动降级、不会整话失败：

| id | 文件 | 大小 | 作用 | 缺了怎么办 |
|---|---|---|---|---|
| `det` | `ogkalu_v4/detector_int8.onnx` | 44 MB | 布局检测 RT-DETR-v2 int8 | **必需** |
| `md` | `ppocr_v6/manga_det_v0.2.onnx` | 1.8 MB | 行分割 / 词框 DBNet | **必需** |
| `qota` | `qota_ocr/model.onnx` | 27 MB | 气泡内韩文 OCR | **必需** |
| `ft` | `manga_ft/` | 1.6 GB | 气泡外拟声词 / 艺术字 OCR（PaddleOCR-VL 微调） | 回退 Qota |
| `sam` | `sam_vit_b.pth` | 375 MB | 字形级分割 SAM ViT-B | 回退笔画/墨迹 mask |
| `lama` | `lama_fp32.onnx` | 208 MB | 背景修复 LaMa ONNX | 回退 OpenCV TELEA |
| `tri` | `tri18b/` | 7.2 GB | 方案自带的 Tri-1.8B 翻译模型（韩→中） | **建议下载**：`auto` 在未配置 LLM 时会优先用它，译文质量与原方案一致；缺了才回落 NLLB / 免费链（CPU 较慢） |

下载方式（三选一，都会走 hf-mirror 镜像回退与断点续传）：

```bash
# 1) 脚本：默认只下核心三个；all 下全部（约 9.5 GB）
bash deploy/download_v3_models.sh core
bash deploy/download_v3_models.sh all
bash deploy/download_v3_models.sh status

# 2) 直接调引擎 CLI
python3 src/manga_v3.py download core ft sam lama
python3 src/manga_v3.py status

# 3) 网页：设置 → 模型管理 → 勾选「v3 · …」下载
```

> **内存提示**：Tri-1.8B 仓库是 fp32（7.2 GB），加载时按 bf16 物化（约 3.6 GB，走 mmap），
> 8 GB 容器实测可用：首次加载约 18 秒，每句生成约 3.6 秒；但**不要和 Ollama `qwen2.5:7b`
> 同时加载**（两者合计会挤爆 8 GB）。SAM+LaMa 峰值约 2 GB。

## 依赖

```bash
pip install -r deploy/requirements-webapp.txt -r deploy/requirements-v3.txt
```

`requirements-v3.txt` 主要多出：`onnxruntime`、`opencv-python-headless`、
`segment-anything`、`torch`、`transformers`、`accelerate`、`safetensors`。
Manga-ft v1.1 使用 **transformers 5.26 原生 PaddleOCR-VL**（同时要求 **jinja2>=3.1.6**）；模型仓库不带自定义
`.py`，不要传 `trust_remote_code`），需要 `transformers>=5.26` / `torch>=2.6`；
旧版 transformers 会给出明确的版本不足提示并自动回退 Qota。
其中 `accelerate` 是 Tri-1.8B 用 `device_map="cpu"` 低内存加载所必需；分词器没带
聊天模板时，代码会自动读取模型目录里的 `chat_template.jinja`。
其中 `segment-anything` 只有用 SAM 时才需要；没装时流水线会自动回退笔画 mask
并在日志里提示，不影响出图。

## 用法

### 网页控制台

设置 → 识别引擎选 **「v3.2 流水线（RT-DETR + 双 OCR + SAM 字形擦除）」**，会多出：

- **v3 翻译后端**：`auto`（有可用 LLM 用 LLM；否则本机有 Tri-1.8B 模型时优先 Tri（参考方案原模型）；再否则本机 NLLB，最后免费链）/
  `llm` / `localmt` / `free` / `tri`
- **v3 出图方式**：`v3`（流水线字形级擦除 + 排版，默认）/ `self`（只用 v3 识别，渲染走本项目）
- **v3 增强模型**：SAM / LaMa / Manga-ft 三个开关（缺模型自动降级）

设置区底部的状态行会显示 v3 是否就绪、已启用哪些增强、缺哪些可选模型。

### 命令行

```bash
# 整话流水线
python3 src/manga_pipeline.py run <漫画地址> --chapters 1 \
    --engine v3 --v3-translate llm

# 本地目录翻译（manga18_dl.py translate）
python3 src/manga18_dl.py translate <目录> --engine v3 \
    --v3-translate auto --v3-render v3

# 单页快速验证（识别 + 占位译文 + 擦除排版）
python3 src/manga_v3.py test 页面.jpg
```

参数：

| 参数 | 说明 |
|---|---|
| `--engine v3` | 启用 v3.2 流水线 |
| `--v3-model-dir DIR` | 模型目录，默认 `MANGA_V3_MODEL_DIR` 或 `src/models/v3` |
| `--v3-translate auto\|llm\|localmt\|free\|tri` | 翻译后端，默认 `auto` |
| `--v3-render v3\|self` | 出图方式，默认 `v3` |
| `--no-v3-sam` / `--no-v3-lama` / `--no-v3-ft` | 关掉对应增强（也可用于排查） |

### HTTP API

`POST /api/jobs` 的 `opts` 增加以下字段（均可省略）：

```json
{
  "engine": "v3",
  "v3_translate": "auto",
  "v3_render": "v3",
  "v3_sam": true,
  "v3_lama": true,
  "v3_ft": true,
  "v3_model_dir": ""
}
```

`GET /api/health` 返回 `v3` 字段（就绪状态、模型目录、缺失模型、可用特性），
`GET /api/system` 的 `engines` 列表包含 `v3`，`GET /api/models` 包含 `v3_det` 等
7 个模型条目并支持 `/api/models/download` 下载。

## 降级与容错

- **缺模型**：核心三个缺失时 `V3Engine.check()` 直接报错，`engine_fallback`
  默认开启时整页/整话退回常规引擎（LLM / RapidOCR / ocr 服务），日志会写原因。
- **缺可选模型**：SAM → 笔画 mask；LaMa → TELEA；Manga-ft → Qota，逐页自动处理。
- **非韩文页 / 混合页**：v3 识别出的韩文占比过低（0 条，或 ≥4 条时不足 35%，
  例如本站常见的「英文正文 + 韩文拟声词」源图）时，这一页自动改用常规多语种
  引擎（RapidOCR / ocr 服务）识别，翻译仍按 `v3_translate` 走；关掉
  `engine_fallback` 则严格只用 v3 结果。
- **输出尺寸**：擦除/排版在 2x 放大图上做，落盘前默认缩回原图尺寸，和站点其它
  引擎输出一致，也避免长条页 2x 后超过 WebP 16383 像素上限；需要 2x 成品可用
  `V3Options(out_2x=True)`。
- **单页异常**：`v3` 擦除/排版失败时该页改用本项目渲染器出图，不中断整话。

## 性能参考（本机 32 线程 CPU，纯 CPU）

| 场景 | 耗时 |
|---|---|
| 单页 720×1600 合成韩文页，核心模型 | 识别约 9.5 s + 擦除排版约 1.6 s |
| 同上，开启 SAM + LaMa | 识别约 9.4 s + 擦除排版约 70 s（SAM 逐字 prompt 较慢） |
| 真实页 720×2500（无 text_free 大图） | 约 18 s |

SAM/LaMa 主要影响 `text_free`（拟声词/艺术字）多的页；只求速度可以只下核心模型，
或关掉 `v3_sam` / `v3_lama`。

## Docker

```bash
# 单服务镜像（webapp 自带 v3 依赖，不再需要 ocr 容器）
docker compose -f deploy/docker-compose.v3.yml up -d --build
```

模型不打进镜像，挂载 `../src/models/v3:/models/v3`；镜像里
`MANGA_OCR_ENGINE=v3` 作为默认引擎，`MANGA_V3_MODEL_DIR=/models/v3`。

## 测试

```bash
python3 -m pytest tests/test_v3_engine.py -q   # v3 引擎单测（25 项）
python3 -m pytest tests -q                     # 全量回归
```
