#!/usr/bin/env bash
# 一键启动网页控制台（Linux / macOS）。Windows 用 start_web.bat。
set -e
cd "$(dirname "$0")"

PORT="${PORT:-8080}"
HOST="${HOST:-127.0.0.1}"
export MANGA_OUT="${MANGA_OUT:-$(pwd)/outputs}"
export MANGA_OCR_URL="${MANGA_OCR_URL:-http://127.0.0.1:8000}"

echo "产物目录 : $MANGA_OUT"
echo "OCR 服务 : $MANGA_OCR_URL"
echo "访问地址 : http://$HOST:$PORT"
echo

cd "$(dirname "$0")/.." && exec python3 src/webapp.py --host "$HOST" --port "$PORT"
