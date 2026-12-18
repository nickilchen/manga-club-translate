# 模型下载源选择（HF / 魔塔国际 / 魔塔国内）

三个模型下载模块（OCR 识别、NLLB 离线翻译、v3.2 流水线）统一通过 `src/model_sources.py` 生成候选地址，可在下载时选择首选源。

## 四种选择

| 选项 | 说明 |
|---|---|
| **智能（推荐）** `auto` | 每个模型用它自己的原生源优先：OCR/NLLB 走魔塔国内，v3 走 HuggingFace。默认项。 |
| **HuggingFace** `hf` | 优先 `huggingface.co`，自动追加 `hf-mirror.com` 镜像。 |
| **魔塔国际** `modelscope_intl` | 优先 `www.modelscope.ai`。 |
| **魔塔国内** `modelscope_cn` | 优先 `www.modelscope.cn`（含裸域名 `modelscope.cn` 备份）。 |

> **无论选哪个，三个源都会作为回退保留**：首选源失败（404 / 超时 / 校验不符）会自动尝试下一个源，不影响最终下载成功。断点续传（`.part`）照常有效。

## 怎么选

### 方式一：网页「模型下载」弹窗

打开控制台 →「模型下载」→ 顶部「下载源」下拉框，选完立即生效，随后下载的模型都走该源。切换通过 `/api/models/source` 接口写入进程内配置。

### 方式二：环境变量（Docker / 启动前设置）

```bash
MANGA_MODEL_SOURCE=hf          # 或 modelscope_intl / modelscope_cn / auto
```

Docker Compose 里加到 `environment` 即可。魔塔创空间在「环境变量」里加同名变量。

### 方式三：命令行

下载脚本同样读环境变量：

```bash
MANGA_MODEL_SOURCE=modelscope_cn python manga_v3.py download core
```

## 关于魔塔国际源的说明

魔塔国际站（`.ai`）与国内站（`.cn`）是**两套独立的模型仓库集合**：

- iic 等官方模型两边都有；
- 大量社区镜像（Xenova、RapidAI、ogkalu、atonlee 等）**只在国内站**。

因此选「魔塔国际」下载这些社区模型时，`.ai` 会返回 404，下载器会自动回退到其它源。若你主要用社区模型，建议用默认的「智能」或「魔塔国内」。

## 自定义镜像（高级）

各模块原有的镜像变量仍然有效，作为末尾补充候选：

| 变量 | 作用模块 |
|---|---|
| `MANGA_OCR_MIRROR` | OCR 识别模型 |
| `MANGA_TRANSLATE_MIRROR` | NLLB 翻译模型 |
| `MANGA_V3_MIRROR` | v3 流水线模型 |
| `MANGA_MODEL_HF_MIRROR` / `HF_ENDPOINT` | HF 镜像（三模块通用）|

## 实现

- 统一模块：`src/model_sources.py`（源归一化、URL 构造、排序去重）
- 三个下载模块已接入：OCR / NLLB / v3 的 `_url_candidates`
- 测试：`tests/test_model_sources.py`（8 个用例）
