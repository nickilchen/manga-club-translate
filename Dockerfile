# syntax=docker/dockerfile:1
# ============================================================================
# all-in-one 全功能镜像：Web 控制台 + 在线阅读器 + 全部 8 种引擎 + v3.2 整页流水线
#
#   一个镜像同时覆盖原来的 deploy/Dockerfile（轻量 CPU）、Dockerfile.gpu、
#   Dockerfile.v3 三个镜像的能力，且 GPU / CPU 机器都能直接跑：
#
#   GPU/CPU 自动选择的实现：
#     1. 基础镜像自带 CUDA 12.4 + cuDNN 9 + torch 2.6（GPU 机器直接用）；
#     2. 只装 onnxruntime-gpu —— 它同时提供 CUDAExecutionProvider 和
#        CPUExecutionProvider，在没显卡的机器上自动走 CPU；
#     3. 代码 manga_gpu.py 先用 nvidia-smi 探测物理显卡，没卡就把 backend
#        定为 cpu，连 CUDA EP 都不会尝试，所以纯 CPU 机器不会报错；
#     4. 需要强制 CPU 排障时设 MANGA_DEVICE=cpu 即可。
#
# 根目录 Dockerfile（与 deploy/Dockerfile 内容一致，方便 docker build . 直接构建）：
#   docker build -t manga-club-webapp:all .
# 也可以显式指定：docker build -f Dockerfile -t manga-club-webapp:all .
# 启动（CPU 机器直接起，GPU 机器加 --gpus all 并装好 nvidia-container-toolkit）：
#   docker compose -f deploy/docker-compose.yml up -d --build
# 或 ModelScope Studio：根目录的 Dockerfile 会被自动识别，入口 src/webapp.py，端口 7860
# ============================================================================
FROM pytorch/pytorch:2.6.0-cuda12.4-cudnn9-runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# 中文字体（嵌字回图 find_cjk_font 必需）+ opencv-headless 运行库 + OpenMP。
RUN apt-get update && apt-get install -y --no-install-recommends \
        fonts-noto-cjk \
        libgl1 \
        libglib2.0-0 \
        libgomp1 \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# ---- Python 依赖 ----
# 先装主清单（含 onnxruntime-gpu、transformers 全家桶、web、tokenizers）。
# torch / CUDA / cuDNN 由基础镜像提供，与 onnxruntime-gpu>=1.17 要求的
# CUDA 12 + cuDNN 9 正好对齐，不在这里重复安装。
COPY deploy/requirements-all.txt ./
RUN pip install --no-cache-dir -r requirements-all.txt

# rapidocr-onnxruntime 1.4.4 会拉 CPU 版 onnxruntime 和 GUI 版 opencv-python：
# 前者会覆盖 onnxruntime-gpu 破坏 GPU 自动选择，后者带来一堆 GUI 系统库。
# 用 --no-deps 装本体，手动补齐它真正需要的包（onnxruntime 由 gpu 版提供，
# opencv 用已装的 headless 版），这样 GPU/CPU 通吃不会退化。
RUN pip install --no-cache-dir --no-deps rapidocr-onnxruntime==1.4.4 \
 && pip install --no-cache-dir \
        "pyclipper>=1.2.0" \
        "Shapely!=2.0.4,>=1.7.1" \
        "six>=1.15.0" \
        "PyYAML" \
        "tqdm"

# ---- 源码全部平铺（模块之间靠同目录 import）----
# 用 glob 拷全部 .py：包含 manga_v3.py / manga_reader.py / manga_llm.py /
# manga18_ocr.py / manga_pipeline.py / version.py 等全部引擎与流水线，
# 杜绝手列清单漏拷某个引擎模块。HTML 模板单独跟进来。
COPY src/*.py ./
COPY src/webui.html src/reader.html ./

# ---- 运行配置 ----
# MANGA_OCR_ENGINE=localmt：单容器自带 OCR + 离线翻译，不依赖外部 ocr 服务；
# 需要走外部服务时设 engine=local / llm / v3 等，8 种引擎代码都在镜像里。
ENV MANGA_OUT=/data/outputs \
    MANGA_OCR_MODELS=/models \
    MANGA_TRANSLATE_MODELS=/models/nllb \
    MANGA_V3_MODEL_DIR=/models/v3 \
    MANGA_OCR_ENGINE=localmt \
    MANGA_DEVICE=auto \
    MANGA_BASE=https://manga18.club

RUN mkdir -p /data/outputs /models /models/v3
VOLUME ["/data/outputs", "/models", "/models/v3"]

EXPOSE 7860

# 带口令探活：MANGA_TOKEN 非空时 /api/health 也会 401，必须把口令拼进 URL。
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD python -c 'import os,urllib.request;t=os.environ.get("MANGA_TOKEN","");urllib.request.urlopen("http://127.0.0.1:7860/api/health?t="+t,timeout=3)' || exit 1

CMD ["python", "webapp.py", "--host", "0.0.0.0", "--port", "7860"]
