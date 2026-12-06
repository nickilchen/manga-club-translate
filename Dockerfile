# syntax=docker/dockerfile:1
# webapp 镜像：轻量控制台（8080），OCR 走独立服务
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements-webapp.txt ./
RUN pip install --no-cache-dir -r requirements-webapp.txt

# 只拷运行时必需的文件，源码里的调试脚本/文档不进镜像
COPY webapp.py webui.html manga_pipeline.py manga18_dl.py manga18_translate.py ./

ENV MANGA_OUT=/data/outputs \
    MANGA_OCR_URL=http://ocr:8000 \
    MANGA_BASE=https://manga18fx.com

RUN mkdir -p /data/outputs
VOLUME ["/data/outputs"]

EXPOSE 8080

# 带口令探活：MANGA_TOKEN 非空时 /api/health 也会 401，必须把口令拼进 URL
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c 'import os,urllib.request;t=os.environ.get("MANGA_TOKEN","");urllib.request.urlopen("http://127.0.0.1:8080/api/health?t="+t,timeout=3)' || exit 1

CMD ["python", "webapp.py", "--host", "0.0.0.0", "--port", "8080"]
