# Manga Club Translate

漫画抓取 + OCR + 翻译 + 一键汉化 + **在线阅读**，支持 **Docker Web / Windows exe / Android APK** 三种形态。

- **翻译**：本地 NLLB（完整离线）/ **大模型（DeepSeek、Qwen、Ollama、vLLM…）** / 视觉大模型看图直翻
- **加速**：OCR 与离线翻译自动走 **CUDA**；本机大模型配合 vLLM/Ollama
- **阅读**：浏览器书架 + 条漫/单页/双页阅读器，原文↔译文切换、进度同步、站点直读

数据源：`manga18fx.com`。

---

## 目录结构

```
.
├── src/                      # 核心源码（模块间同目录 import，勿拆分）
│   ├── webapp.py             # FastAPI Web 服务（7860）
│   ├── webui.html            # 网页控制台
│   ├── reader.html           # 在线阅读器（书架 + 阅读）
│   ├── manga_pipeline.py     # 汉化流水线
│   ├── manga18_dl.py         # 站点抓取核心
│   ├── manga18_translate.py  # 翻译引擎（vision / llm / ocr / localmt / v3 …）
│   ├── manga_v3.py           # v3.2 整页流水线（RT-DETR + 双 OCR + SAM/LaMa 字形擦除）
│   ├── manga_llm.py          # 大模型客户端 + 整页批量翻译
│   ├── manga_gpu.py          # GPU 探测（CUDA / MPS / onnxruntime EP）
│   ├── manga_reader.py       # 书架、章节、进度、图片代理
│   ├── manga_persist.py      # 魔塔创空间持久化引导（重定向到 /mnt/workspace）
│   ├── model_sources.py      # 模型下载源选择（HF / 魔塔国际 / 魔塔国内）
│   ├── *.py                  # GUI / 备用 OCR 引擎 / nhentai 支持
│   └── ocr/                  # OCR 服务（8000，独立部署）
│       ├── app.py            # OCR HTTP 接口
│       ├── ocr_multilang.py  # 多语言识别（中英日韩）
│       ├── hanify.py         # 译文烧回图片
│       ├── translator.py     # opus-mt / NLLB 翻译
│       └── Dockerfile        # OCR 镜像
│
├── deploy/                   # Docker 部署
│   ├── Dockerfile            # webapp 镜像（CPU）
│   ├── Dockerfile.gpu        # webapp 镜像（CUDA）
│   ├── docker-compose.yml          # 本地构建双服务
│   ├── docker-compose.gpu.yml      # GPU + 可选 Ollama
│   ├── docker-compose.hub.yml      # 直接拉 Hub 镜像
│   └── requirements-webapp.txt
│
├── desktop/                  # Windows exe（PyInstaller + WebView 壳）
├── mobile/                   # Android APK（WebView 壳）
├── scripts/                  # 运维脚本
├── tests/                    # 测试
├── docs/                     # 详细文档
└── outputs/                  # 产物（gitignore）
```

---

## 四种使用方式

### 1. Docker Web（服务端，功能最全）

**All-in-one 单容器版（推荐）**——一个镜像含 Web 控制台 + 看书页 + 全部 8 种引擎 + v3.2 流水线，GPU/CPU 自动选择：

```bash
cp deploy/.env.example .env
# CPU 机器
docker compose -f deploy/docker-compose.all.yml up -d --build
# GPU 机器（装好 nvidia-container-toolkit 后）
docker compose -f deploy/docker-compose.all.yml -f deploy/docker-compose.all.gpu.yml up -d --build
```

访问 `http://localhost:7860`。详情见 [docs/DOCKER.md](docs/DOCKER.md)。

要接本机大模型 Ollama（镜像已内置 ollama 客户端与本地 OCR，翻译走 ollama），再叠一层：

```bash
docker compose -f deploy/docker-compose.all.yml \
               -f deploy/docker-compose.all.ollama.yml up -d --build
# GPU 机器再加 -f deploy/docker-compose.all.gpu.yml，ollama 与 webapp 都用显卡
```

复用宿主机 `~/.ollama/models`，ollama 仅在 docker 内网可达，不占宿主机 11434 端口。

传统双容器版（轻量 webapp + 独立 ocr 服务）：`docker compose -f deploy/docker-compose.yml up -d --build`。

有 NVIDIA 显卡时用 GPU 版（OCR/翻译提速 5~10 倍）：

```bash
docker compose -f deploy/docker-compose.gpu.yml up -d --build
```

预构建镜像：`nickill/manga-club-webapp`、`nickill/manga-club-ocr`。

### 2. 本机命令行（无 Docker，直接跑源码）

已装好 Python 依赖（`deploy/requirements-webapp.txt` + `src/ocr/requirements.txt`）、
OCR/翻译模型放在 `src/ocr/models/`、本机有 Ollama 时，可以直接用命令行起服务：

```bash
cp deploy/.env.example deploy/.env    # 配 MANGA_TOKEN 等
bash deploy/start-local.sh            # 启动 Ollama + OCR(8000) + Web(8080) + 隧道(可选)
bash deploy/stop-local.sh             # 停止
```

`start-local.sh` 会依次拉起：

| 进程 | 端口 | 说明 |
|---|---|---|
| `ollama serve` | 127.0.0.1:11434 | 大模型翻译（`MANGA_LLM_MODEL`，默认 qwen2.5:7b） |
| `src/ocr/app.py` | 127.0.0.1:8000 | OCR 服务，模型在 `src/ocr/models/` |
| `src/webapp.py` | 0.0.0.0:8080 | Web 控制台 |
| `cloudflared` | — | 公网隧道，`deploy/named-tunnel/cloudflared/tunnel.token` 存在才启动 |

pid 记在 `deploy/.run/`，日志在 `deploy/logs/`。前端引擎选「大模型翻译」并勾选
「极致精度 / llm_hq」（OCR 走 8000 服务、翻译走 Ollama）。

### 3. Windows exe（桌面壳）

exe 是一个 WebView 桌面窗口，连接后端的 Web 服务。因为核心依赖（OCR / torch）体积大且不适合塞进 exe，桌面端走「瘦客户端 + 服务端」模式。

见 [desktop/README.md](desktop/README.md)。

### 4. Android APK（WebView 壳）

APK 是 Android WebView 壳，加载同一个 Web 服务地址，默认直接进阅读器。

见 [mobile/README.md](mobile/README.md) 和 [docs/BUILD_APK.md](docs/BUILD_APK.md)；
方案与原生路线见 [docs/ANDROID.md](docs/ANDROID.md)。

---

## 翻译引擎

| 引擎 | 识别 | 翻译 | 联网 | 适用 |
|---|---|---|---|---|
| `localmt` | RapidOCR | NLLB-600M | 否 | 完全离线、零成本（默认） |
| `llm` | RapidOCR | **大模型** | 云端要 / 本机不要 | 质量优先，日常推荐 |
| `vision` | 大模型 | 同一个模型 | 是 | OCR 认不出的艺术字兜底 |
| `ocr` | RapidOCR | 免费接口链 | 是 | 没 Key 又不想下模型 |
| `local` / `umi` / `paddle` / `ppocr` | 外部服务 | 各自配套 | 视配置 | 已有服务或特定引擎 |
| `v3` | RT-DETR + DBNet + Qota / Manga-ft | 站点翻译链 / Tri-1.8B | 视翻译后端 | 韩漫整页：字形级擦除 + LaMa 修复 + Noto 排版 |

大模型支持 OpenAI / DeepSeek / 通义 / 智谱 / Kimi / 硅基流动 / OpenRouter / Gemini，
以及本机 Ollama / vLLM / LM Studio —— 都是 OpenAI 兼容接口，换 base 即可。

配置与调优见 [docs/LLM_GPU.md](docs/LLM_GPU.md)。

### v3.2 整页流水线（`engine=v3`）

面向**韩文原页**的 7 阶段流水线：RT-DETR 布局检测 → DBNet 行分割 → Qota（气泡内）/
Manga-ft（气泡外拟声词）双 OCR → 站点翻译链（LLM / NLLB / 免费 / Tri）→
**字形级 mask 擦除**（SAM ViT-B + LaMa 补背景）→ Noto 排版。核心模型仅约 73 MB，
增强模型（Manga-ft 1.6 GB / SAM 375 MB / LaMa 208 MB）可选，缺了自动降级。

```bash
bash deploy/download_v3_models.sh core    # 核心三个模型
bash deploy/download_v3_models.sh all     # 含增强模型（约 9.5 GB，Tri 一般不需要）
pip install -r deploy/requirements-v3.txt # v3 依赖（onnxruntime / segment-anything / torch）
```

网页端在「识别引擎」里选 **v3.2 流水线** 即可；完整说明见
[docs/V3_PIPELINE.md](docs/V3_PIPELINE.md)。

---

## 在线阅读

控制台右上角「看书 →」进入 `/reader`：

- 书架自动扫描 `outputs/`，显示话数/页数/已汉化话数/读到哪；支持按书名搜索、有译文/仅原文筛选
- **书架管理**：点「管理」可批量删除漫画、单本改名、在目录里删除单话；删除需二次确认，路径越界会被拒绝
- 翻译完成后点「去书架看 →」直接打开刚翻的那一话，新话即时可见
- 条漫连续滚动、单页、双页三种模式；原文↔译文一键切
- 键盘 / 触摸手势 / 缩放 / 全屏；进度自动保存，三端共享
- 「在线直读」粘章节地址即可看站点原图，不下载（图片经服务端代理绕防盗链）
- exe 桌面版 / Web / Docker 共用同一套书架代码，管理功能三端一致

详见 [docs/READER.md](docs/READER.md)。

---

## 架构说明

三种客户端共享同一个后端：

```
        ┌──────────────┐
        │   浏览器      │  ← Docker Web 自带
        ├──────────────┤
        │ Windows exe  │  ← WebView 壳
        ├──────────────┤
        │ Android APK  │  ← WebView 壳
        └──────┬───────┘
               │ HTTP
        ┌──────▼───────┐        ┌──────────────────┐
        │  webapp:7860 │───────▶│ 大模型 API / 本机  │
        │ 控制台 + 阅读 │        │ DeepSeek·vLLM·Ollama│
        └──────┬───────┘        └──────────────────┘
               │
        ┌──────▼───────┐
        │  OCR + NLLB  │  RapidOCR / NLLB（CUDA 可选）
        └──────────────┘
```

**为什么 exe / apk 都是壳？** 核心功能依赖 `rapidocr-onnxruntime` + `onnxruntime` + 模型（约 1GB）。
服务端部署一次（有 GPU 更好），三端共用，才是可控的方案。手机只做「看」，
把算力留在有显卡的那台机器上。

---

## 本地开发

```bash
# 后端
cd src && python3 webapp.py --host 127.0.0.1 --port 7860
cd src/ocr && python3 app.py           # 另一个终端（可选，webapp 内置 OCR）

# 自检（不联网）
python3 src/manga_llm.py
python3 src/manga_gpu.py
python3 src/manga_reader.py

# 测试
cd tests && PYTHONPATH=../src python3 -m pytest
```

---

## 安全

`webapp` 无内建账号体系，靠 `MANGA_TOKEN` 口令。公网部署务必设置口令，或只监听
`127.0.0.1` 由反代加认证。阅读器的图片代理已做 SSRF 防护（只放行公网图片、
拒绝内网/元数据地址），但仍不建议无口令裸奔。

---

## 文档

| 文档 | 内容 |
|---|---|
| [docs/LLM_GPU.md](docs/LLM_GPU.md) | 大模型服务商、术语表、GPU 安装与调优、排障 |
| [docs/READER.md](docs/READER.md) | 阅读器功能、接口、进度、代理安全 |
| [docs/ANDROID.md](docs/ANDROID.md) | 安卓三条路线对比、原生 Compose 方案、接口契约 |
| [docs/BUILD_APK.md](docs/BUILD_APK.md) | 打包与签名 |
| [docs/DOCKER.md](docs/DOCKER.md) | Docker 部署 |
| [docs/MODELSCOPE.md](docs/MODELSCOPE.md) | 魔塔创空间部署 + 持久化（`/mnt/workspace`）|
| [docs/MODEL_SOURCES.md](docs/MODEL_SOURCES.md) | 模型下载源选择（HF / 魔塔国际 / 魔塔国内）|
| [docs/DEPLOY.md](docs/DEPLOY.md) | 服务器部署与隧道 |
| [deploy/named-tunnel/README.md](deploy/named-tunnel/README.md) | 路径 B：命名隧道（域名永久固定、零入站端口） |
| [docs/PIPELINE_README.md](docs/PIPELINE_README.md) | 流水线细节 |
| [docs/LEGACY_README.md](docs/LEGACY_README.md) | 历史文档（原 832 行 README 及修复记录） |

