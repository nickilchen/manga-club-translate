# syntax=docker/dockerfile:1
# OCR 服务镜像（8000）：RapidOCR + argostranslate 离线翻译
#
# 模型不打进镜像（约 2.8GB），挂在 /app/models 卷上，首次启动自动下载。
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PORT=8000

# fonts-noto-cjk 是硬需求：hanify.py 把译文烧进图片时读
# /usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc
# libgl1/libxcb1 等：rapidocr 会拉 GUI 版 opencv-python（非 headless），
# 缺这些库时 import cv2 直接报 libxcb.so.1 not found，OCR 全废。
RUN apt-get update && apt-get install -y --no-install-recommends \
        fonts-noto-cjk \
        libglib2.0-0 \
        libgl1 \
        libgomp1 \
        libxcb1 \
        libsm6 \
        libxext6 \
        libxrender1 \
        ca-certificates \
        curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 关键：必须先单独装 CPU 版 torch。
# argostranslate 依赖 stanza，stanza 依赖 torch；若交给 pip 自动解析，
# 默认会拉 CUDA 版 torch + nvidia-cudnn/cublas/triton 全家桶，凭空多出 4GB 且无 GPU 也用不上。
# 先把 CPU 版装好，后续 stanza 见到已满足的 torch 就不会再动它。
RUN pip install --no-cache-dir \
        --index-url https://download.pytorch.org/whl/cpu \
        "torch>=2.2"

COPY requirements-docker.txt ./
RUN pip install --no-cache-dir -r requirements-docker.txt

# transformers 是翻译的硬依赖，不是可选项。
# translator.py 的 _translate_en 走 opus-mt-en-zh，缺 transformers 时它直接 return 原文，
# 表现为「OCR 正常、译文等于原文」的静默降级，很难排查，所以这里无条件装。
RUN pip install --no-cache-dir transformers sentencepiece

COPY app.py hanify.py ocr_multilang.py translator.py vl_worker.py download_models.py ./
COPY entrypoint.sh ./
RUN chmod +x entrypoint.sh && mkdir -p /app/models /app/uploads

VOLUME ["/app/models"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=5 \
    CMD curl -fsS http://127.0.0.1:8000/health || exit 1

ENTRYPOINT ["/app/entrypoint.sh"]
