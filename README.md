# Manga Club Translate

漫画抓取 + OCR + 在线翻译 + 一键汉化，支持 **Docker Web / Windows exe / Android APK** 三种形态。

数据源：`manga18fx.com`。

---

## 目录结构

```
.
├── src/                      # 核心源码（模块间同目录 import，勿拆分）
│   ├── webapp.py             # FastAPI Web 服务（8080）
│   ├── webui.html            # 网页控制台
│   ├── manga_pipeline.py     # 汉化流水线
│   ├── manga18_dl.py         # 站点抓取核心
│   ├── manga18_translate.py  # 翻译引擎
│   ├── *.py                  # GUI / 备用 OCR 引擎 / nhentai 支持
│   └── ocr/                  # OCR 服务（8000，独立部署）
│       ├── app.py            # OCR HTTP 接口
│       ├── ocr_multilang.py  # 多语言识别（中英日韩）
│       ├── hanify.py         # 译文烧回图片
│       ├── translator.py     # opus-mt / NLLB 翻译
│       └── Dockerfile        # OCR 镜像
│
├── deploy/                   # Docker 部署
│   ├── Dockerfile            # webapp 镜像
│   ├── docker-compose.yml          # 本地构建双服务
│   ├── docker-compose.hub.yml      # 直接拉 Hub 镜像
│   └── requirements-webapp.txt
│
├── desktop/                  # Windows exe（PyInstaller + WebView 壳）
├── mobile/                   # Android APK（WebView 壳）
├── scripts/                  # 运维脚本
│   ├── restart_public.sh     # 一键恢复 + Cloudflare 临时隧道
│   ├── windows/              # Windows 启动脚本
│   └── dev-debug/            # 开发期一次性调试脚本
├── tests/                    # 测试
├── docs/                     # 详细文档
└── outputs/                  # 产物（gitignore）
```

---

## 三种使用方式

### 1. Docker Web（服务端，功能最全）

```bash
cp deploy/.env.example .env
docker compose -f deploy/docker-compose.yml up -d --build
```

访问 `http://localhost:8080`。详情见 [docs/DOCKER.md](docs/DOCKER.md)。

预构建镜像：`nickill/manga-club-webapp`、`nickill/manga-club-ocr`。

### 2. Windows exe（桌面壳）

exe 是一个 WebView 桌面窗口，连接后端的 Web 服务。因为核心依赖（OCR / torch）体积大且不适合塞进 exe，桌面端走「瘦客户端 + 服务端」模式。

见 [desktop/README.md](desktop/README.md) 和 [docs/BUILD_EXE.md](docs/BUILD_EXE.md)。

### 3. Android APK（WebView 壳）

APK 是 Android WebView 壳，加载同一个 Web 服务地址。Python 后端（含 torch）无法在 Android 上原生运行，因此移动端同样走服务端模式。

见 [mobile/README.md](mobile/README.md) 和 [docs/BUILD_APK.md](docs/BUILD_APK.md)。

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
        ┌──────▼───────┐
        │  webapp:8080 │  FastAPI 控制台
        └──────┬───────┘
               │ HTTP
        ┌──────▼───────┐
        │   ocr:8000   │  OCR + 翻译
        └──────────────┘
```

**为什么 exe / apk 都是壳？** 核心功能依赖 `rapidocr-onnxruntime` + `torch` + `transformers`，模型 2.8GB。塞进桌面/移动安装包会导致体积爆炸且跨平台兼容极差。服务端部署一次，三端共用，才是可控的方案。

---

## 本地开发

```bash
# 后端
cd src && python3 webapp.py --host 127.0.0.1 --port 8080
cd src/ocr && python3 app.py           # 另一个终端

# 测试
cd tests && python3 -m pytest
```

---

## 安全

`webapp` 无内建鉴权，靠 `MANGA_TOKEN` 口令。公网部署务必设置口令，或只监听 `127.0.0.1` 由反代加认证。

---

历史文档（原 832 行 README 及各修复记录）在 [docs/LEGACY_README.md](docs/LEGACY_README.md)。
