# Docker 部署

三套编排：**all-in-one 全功能版**（`docker-compose.all.yml`，推荐）、CPU 版（`docker-compose.yml`）和 GPU 版（`docker-compose.gpu.yml`）。

## All-in-one 单容器全功能版（新）

`deploy/Dockerfile` 已升级为**一个镜像包含全部功能**：Web 控制台 + 在线阅读器 + 全部 8 种引擎（localmt / llm / vision / ocr / local / umi / paddle / ppocr）+ v3.2 整页流水线 + 离线翻译。不依赖独立的 ocr 服务，且 **GPU / CPU 机器自动选择**。

```bash
# CPU 机器：直接起，自动走 CPUExecutionProvider
docker compose -f deploy/docker-compose.all.yml up -d --build

# GPU 机器：装好 nvidia-container-toolkit 后叠加 GPU 层，自动用 CUDA + torch
docker compose -f deploy/docker-compose.all.yml \
               -f deploy/docker-compose.all.gpu.yml up -d --build
```

**自动选择的原理**：基础镜像自带 CUDA 12.4 + cuDNN 9 + torch 2.6，只装 `onnxruntime-gpu`（同时提供 CPU / CUDA 两种 provider）；代码 `manga_gpu.py` 先探测 `nvidia-smi`，有卡才把 CUDA 放第一位，没卡自动降级 CPU，无需改任何配置。排障时可用 `MANGA_DEVICE=cpu` 强制关 GPU。

镜像约 8~10GB（含 torch + CUDA），模型不打进镜像：OCR / NLLB 挂载到 `../models`，v3 模型挂载到 `../src/models/v3`，首次使用自动下载、升级镜像不丢。依赖清单见 `deploy/requirements-all.txt`。

**接本机大模型 Ollama**：镜像里已内置调用 ollama 的客户端代码和本地 OCR，只需再叠一层官方 ollama 容器，把翻译切到本机大模型（OCR + 嵌字仍在单容器内完成）：

```bash
# CPU 机器：all-in-one + ollama
docker compose -f deploy/docker-compose.all.yml \
               -f deploy/docker-compose.all.ollama.yml up -d --build

# GPU 机器：再叠加 GPU 层，ollama 与 webapp 都能用显卡
docker compose -f deploy/docker-compose.all.yml \
               -f deploy/docker-compose.all.ollama.yml \
               -f deploy/docker-compose.all.gpu.yml up -d --build
```

叠加层复用宿主机 `~/.ollama/models`（可用 `OLLAMA_MODELS_HOST` 改路径），模型不用重下；ollama 只在 docker 内网可达，不占宿主机 11434 端口（避免与宿主机已有的 `ollama serve` 冲突），webapp 通过 `http://ollama:11434/v1` 访问。首次若模型目录为空：

```bash
docker exec -it manga-ollama-all ollama pull qwen2.5:7b
```

前端引擎选「大模型翻译」，服务商即 ollama、地址 `http://ollama:11434/v1`、模型 `qwen2.5:7b`。健康检查的 `llm` 项会显示 `qwen2.5:7b @ http://ollama:11434/v1（本机）`。

| 服务 | 镜像 | 端口 | 作用 |
|---|---|---|---|
| `webapp` | `manga-club-webapp` | 7860 | 网页控制台 + 在线阅读器，对外唯一入口 |
| `ocr` | `manga-club-ocr` | 8000 | OCR + 离线翻译，仅容器网络内可达（CPU 编排使用） |
| `ollama` | `ollama/ollama` | 11434 | 本机大模型（GPU 编排，可选） |

## 快速开始

### 方式一：直接拉预构建镜像（推荐，不用源码）

```bash
docker compose -f docker-compose.hub.yml up -d
```

镜像已发布到 Docker Hub：

| 镜像 | 压缩体积 |
|---|---|
| [`nickill/manga-club-webapp`](https://hub.docker.com/r/nickill/manga-club-webapp) | 61.8 MB |
| [`nickill/manga-club-ocr`](https://hub.docker.com/r/nickill/manga-club-ocr) | 778.9 MB |

### 方式二：本地构建

```bash
cp .env.example .env      # 按需改 MANGA_TOKEN
docker compose up -d --build
docker compose logs -f webapp
```

打开 `http://localhost:7860`（设了 `MANGA_TOKEN` 则访问 `http://localhost:7860/?t=你的口令`）。

首次启动 OCR 容器会自动下载约 2.8GB 模型到 `ocr-models` 卷，下载完自动拉起服务，无需手动重启。看进度：

```bash
docker compose logs -f ocr
```

## 关于模型体积

模型（NLLB / opus-mt / PP-OCRv5）合计 3.8GB，**没有打进镜像**——镜像只含代码和 Python 依赖，模型挂在命名卷 `ocr-models` 上。这样：

- 镜像小、推送快
- 重建镜像不用重下模型
- 想换模型只删卷不动镜像

如果宿主机上已有现成模型目录，可以改成绑定挂载，省掉下载：

```yaml
# docker-compose.yml 的 ocr.volumes
- /path/to/manga-ocr/models:/app/models
```

## 镜像体积参考

| 镜像 | 大小 | 说明 |
|---|---|---|
| `manga-club-webapp` | 181 MB | python-slim + fastapi / requests / bs4 |
| `manga-club-ocr` | 2.51 GB | CPU torch + transformers + onnxruntime + opencv + argostranslate |

OCR 镜像偏大，是翻译链路绕不开 `torch` 导致的：

- `argostranslate` 依赖 `stanza`，`stanza` 依赖 `torch`
- `translator.py` 的 opus-mt / NLLB 翻译直接 `import transformers`，缺了它 `_translate_en` 会**静默返回原文**（表现为「OCR 正常但译文等于原文」，很难查）

两者都固定装 **CPU 版** torch。这一步很关键：如果不显式指定 CPU 源，pip 会拉 CUDA 版 torch 加 `nvidia-cudnn` / `cublas` / `triton` 一整套，镜像直接涨到 5 GB+，而没有 GPU 的机器上这些库纯属浪费。

## 踩过的两个坑（已在 Dockerfile 里处理）

**1. `import cv2` 报 `libxcb.so.1 not found`**

`rapidocr-onnxruntime` 依赖的是 GUI 版 `opencv-python`，不是 headless 版，需要 `libgl1` / `libxcb1` / `libxext6` 等系统库。构建能过，但容器一跑 OCR 就崩。Dockerfile 里已装齐。

**2. 翻译静默降级成原文**

缺 `transformers` 时 `translator.py` 不报错，直接返回原文。所以 `transformers` 是硬依赖，不是可选项，Dockerfile 里无条件安装。

## 常用操作

```bash
docker compose ps                      # 状态
docker compose logs -f --tail=100      # 全部日志
docker compose restart webapp          # 重启单个服务
docker compose down                    # 停止（保留卷和数据）
docker compose down -v                 # 连模型卷一起删（下次要重下 2.8G）
docker compose build --no-cache webapp # 强制重建
```

产物落在宿主机的 `./outputs`，容器删了也不丢。

## GPU 版（OCR / 翻译提速）

有 NVIDIA 显卡时用 GPU 编排，OCR 与 NLLB 都跑 CUDA：

```bash
# 前置：宿主机装 nvidia-container-toolkit，nvidia-smi 能出卡
docker compose -f deploy/docker-compose.gpu.yml up -d --build

# 连本机大模型一起起（可选）
docker compose -f deploy/docker-compose.gpu.yml --profile llm up -d
docker exec -it manga-ollama ollama pull qwen2.5:7b
```

验证卡有没有被用上：

```bash
docker exec manga-webapp python -c "import manga_gpu;print(manga_gpu.describe())"
```

GPU 镜像基于 `pytorch/pytorch:2.6.0-cuda12.4-cudnn9-runtime`，体积约 3GB，但省掉
「onnxruntime-gpu 与 CUDA/cuDNN 版本对不上」的绝大多数坑。详见
[LLM_GPU.md](LLM_GPU.md)。

## 只跑 webapp（OCR 用外部服务）

不想跑 OCR 容器时，把 `MANGA_OCR_URL` 指向已有的 OCR 服务即可：

```bash
docker build -t manga-club-webapp .
docker run -d --name manga-web \
  -p 7860:7860 \
  -e MANGA_TOKEN=你的口令 \
  -e MANGA_OCR_URL=http://你的OCR地址:8000 \
  -e MANGA_OCR_ENGINE=local \
  -v $(pwd)/outputs:/data/outputs \
  manga-club-webapp
```

> `MANGA_OCR_ENGINE=local` 是 CPU 镜像的默认值：镜像里没有 rapidocr/onnxruntime，
> 识别必须走外部 OCR 服务。想要「单容器全离线」用 GPU 镜像或本机跑源码。

## 配合公网访问

容器起好后，用 Cloudflare Tunnel 把 7860 暴露出去（域名固定、无限流量）：

```bash
cloudflared tunnel --url http://127.0.0.1:7860
```

或者按命名隧道方式绑自己的域名，见项目根目录的隧道脚本。

## 更新镜像到 Docker Hub

改了代码后重新发布：

```bash
docker login -u nickill

docker build -t nickill/manga-club-webapp:latest .
docker build -t nickill/manga-club-ocr:latest ./ocr

docker push nickill/manga-club-webapp:latest
docker push nickill/manga-club-ocr:latest
```

`docker-compose.hub.yml` 里的镜像名要跟 Docker Hub 账号一致，换账号时记得一起改。

## 安全提醒

`webapp` 本身**没有鉴权**，只靠 `MANGA_TOKEN` 做简单口令校验。直接映射到公网前务必：

1. 设置足够长的 `MANGA_TOKEN`
2. 或者只监听 `127.0.0.1`，由反向代理加认证

改端口绑定：

```yaml
ports:
  - "127.0.0.1:7860:7860"
```

## v3.2 流水线镜像（可选）

需要 `engine=v3`（RT-DETR + DBNet + Qota + SAM/LaMa）时用专门的镜像，它比轻量
webapp 镜像多装 `deploy/requirements-v3.txt`，且不依赖 ocr 容器：

```bash
bash deploy/download_v3_models.sh core    # 模型先下到 src/models/v3（宿主机）
docker compose -f deploy/docker-compose.v3.yml up -d --build
```

模型通过卷 `../src/models/v3:/models/v3` 挂载，不打进镜像；没有模型也能启动，
界面会提示缺哪些。详见 [V3_PIPELINE.md](V3_PIPELINE.md)。
