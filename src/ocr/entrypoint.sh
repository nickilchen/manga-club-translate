#!/usr/bin/env bash
# OCR 容器入口：检查模型 → 按需下载 → 启动服务
set -u

MODELS=/app/models
NEED=0

for f in "$MODELS/v5_server/rec.onnx" "$MODELS/v5_korean/rec.onnx"; do
    [ -f "$f" ] || NEED=1
done

if [ "$NEED" = "1" ]; then
    if [ "${AUTO_DOWNLOAD_MODELS:-1}" = "1" ]; then
        echo "[entrypoint] 模型不完整，开始下载（约 2.8GB，首次启动会比较久）..."
        python download_models.py || echo "[entrypoint] 下载失败，服务仍启动，但 OCR 可能不可用"
    else
        echo "[entrypoint] 模型不完整，AUTO_DOWNLOAD_MODELS=0 跳过下载"
    fi
else
    echo "[entrypoint] 模型已就绪"
fi

exec python app.py
