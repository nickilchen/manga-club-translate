#!/usr/bin/env bash
# 本机（非 Docker）命令行启动 manga-club-translate
#
# 启动 5 个进程，pid 记在 deploy/.run/，日志写 deploy/logs/：
#   1. ollama serve      —— 大模型翻译（127.0.0.1:11434，需已安装 ollama 并拉过模型）
#   2. llm_server.py     —— Qwenputer 本机推理（127.0.0.1:11435，可选，有模型目录才启动）
#   3. src/ocr/app.py    —— OCR 服务（127.0.0.1:8000，模型放 src/ocr/models/）
#   4. src/webapp.py     —— Web 控制台（0.0.0.0:8080）
#   5. cloudflared       —— 公网隧道（可选，有 tunnel.token 才启动）
#
# 用法：
#   bash deploy/start-local.sh     # 启动（已启动的会跳过）
#   bash deploy/stop-local.sh      # 停止
#
# 配置从 deploy/.env 读取（可选），可用环境变量覆盖：
#   MANGA_TOKEN=xxx WEB_PORT=8080 OCR_PORT=8000 bash deploy/start-local.sh
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJ="$(cd "$DIR/.." && pwd)"
RUN_DIR="$DIR/.run"
LOG_DIR="$DIR/logs"
mkdir -p "$RUN_DIR" "$LOG_DIR"

# 读取 deploy/.env（存在才读）
if [ -f "$DIR/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . "$DIR/.env"
  set +a
fi

PY="${PYTHON:-python3}"
OCR_PORT="${OCR_PORT:-8000}"
WEB_PORT="${WEB_PORT:-8080}"
OLLAMA_PORT="${OLLAMA_PORT:-11434}"
MANGA_OUT="${MANGA_OUT:-$DIR/outputs}"
MANGA_OCR_ENGINE="${MANGA_OCR_ENGINE:-llm}"
MANGA_LLM_PROVIDER="${MANGA_LLM_PROVIDER:-ollama}"
MANGA_LLM_BASE="${MANGA_LLM_BASE:-http://127.0.0.1:$OLLAMA_PORT/v1}"
MANGA_LLM_MODEL="${MANGA_LLM_MODEL:-qwen2.5:7b}"
MANGA_TOKEN="${MANGA_TOKEN:-}"
MANGA_BASE="${MANGA_BASE:-https://manga18fx.com}"
MANGA_DEVICE="${MANGA_DEVICE:-auto}"
MANGA_LLM_KEY="${MANGA_LLM_KEY:-}"
MANGA_LLM_GLOSSARY="${MANGA_LLM_GLOSSARY:-}"
TOKEN_FILE="$DIR/named-tunnel/cloudflared/tunnel.token"
QWENPUTER_PORT="${QWENPUTER_PORT:-11435}"
QWENPUTER_MODEL_DIR="${QWENPUTER_MODEL_DIR:-/workspace/models/qwenputer-fs}"
LLM_VENV_PY="$DIR/.venv-llm/bin/python"
# v3.2 流水线（engine=v3）模型目录，缺模型不影响启动，只会在界面提示未就绪
MANGA_V3_MODEL_DIR="${MANGA_V3_MODEL_DIR:-$PROJ/src/models/v3}"

alive() { [ -f "$1" ] && kill -0 "$(cat "$1")" 2>/dev/null; }

wait_http() { # url seconds label
  local url="$1" secs="$2" label="$3" i
  for i in $(seq 1 "$secs"); do
    if curl -fsS --max-time 2 "$url" >/dev/null 2>&1; then
      echo "  ✓ $label 就绪"
      return 0
    fi
    sleep 1
  done
  echo "  ✗ $label 在 ${secs}s 内未就绪，看 $LOG_DIR 下的日志" >&2
  return 1
}

# ---------- 1. Ollama ----------
start_ollama() {
  if alive "$RUN_DIR/ollama.pid"; then
    echo "  ollama 已在运行（pid $(cat "$RUN_DIR/ollama.pid")）"
    return 0
  fi
  if curl -fsS --max-time 2 "http://127.0.0.1:$OLLAMA_PORT/api/tags" >/dev/null 2>&1; then
    echo "  ollama 已在运行（外部进程），跳过"
    return 0
  fi
  if ! command -v ollama >/dev/null 2>&1; then
    echo "  ! 未找到 ollama 命令，跳过（离线翻译仍可用，但 engine=llm 不可用）" >&2
    return 0
  fi
  echo "  启动 ollama serve ..."
  ( cd "$PROJ" && exec nohup env HOME="${HOME:-/root}" \
      OLLAMA_HOST="127.0.0.1:$OLLAMA_PORT" \
      OLLAMA_KEEP_ALIVE="${OLLAMA_KEEP_ALIVE:-30m}" \
      ollama serve >>"$LOG_DIR/ollama.log" 2>&1 ) &
  echo $! > "$RUN_DIR/ollama.pid"
  wait_http "http://127.0.0.1:$OLLAMA_PORT/api/tags" 30 "Ollama"
}

# ---------- 1.5 Qwenputer 本机推理服务（可选） ----------
start_qwenputer() {
  if alive "$RUN_DIR/qwenputer.pid"; then
    echo "  Qwenputer 已在运行（pid $(cat "$RUN_DIR/qwenputer.pid")）"
    return 0
  fi
  if curl -fsS --max-time 2 "http://127.0.0.1:$QWENPUTER_PORT/health" >/dev/null 2>&1; then
    echo "  Qwenputer 已在运行（外部进程），跳过"
    return 0
  fi
  if [ ! -d "$QWENPUTER_MODEL_DIR" ] || [ ! -x "$LLM_VENV_PY" ]; then
    echo "  跳过 Qwenputer：缺模型目录（$QWENPUTER_MODEL_DIR）或 venv（$LLM_VENV_PY）"
    return 0
  fi
  echo "  启动 Qwenputer 推理服务（端口 $QWENPUTER_PORT，加载约 22GB，需几十秒）..."
  ( cd "$PROJ" && exec nohup "$LLM_VENV_PY" deploy/llm_server.py \
      --model "$QWENPUTER_MODEL_DIR" --served-name qwenputer-fs \
      --host 127.0.0.1 --port "$QWENPUTER_PORT" >>"$LOG_DIR/qwenputer.log" 2>&1 ) &
  echo $! > "$RUN_DIR/qwenputer.pid"
  wait_http "http://127.0.0.1:$QWENPUTER_PORT/health" 300 "Qwenputer 推理服务"
}

# ---------- 2. OCR 服务 ----------
start_ocr() {
  if alive "$RUN_DIR/ocr.pid"; then
    echo "  OCR 服务已在运行（pid $(cat "$RUN_DIR/ocr.pid")）"
    return 0
  fi
  if curl -fsS --max-time 2 "http://127.0.0.1:$OCR_PORT/health" >/dev/null 2>&1; then
    echo "  OCR 服务已在运行（外部进程），跳过"
    return 0
  fi
  echo "  启动 OCR 服务（src/ocr/app.py，端口 $OCR_PORT）..."
  ( cd "$PROJ/src/ocr" && exec nohup env PORT="$OCR_PORT" "$PY" app.py >>"$LOG_DIR/ocr.log" 2>&1 ) &
  echo $! > "$RUN_DIR/ocr.pid"
  wait_http "http://127.0.0.1:$OCR_PORT/health" 120 "OCR 服务"
}

# ---------- 3. Web 控制台 ----------
start_web() {
  if alive "$RUN_DIR/webapp.pid"; then
    echo "  Web 控制台已在运行（pid $(cat "$RUN_DIR/webapp.pid")）"
    return 0
  fi
  echo "  启动 Web 控制台（src/webapp.py，端口 $WEB_PORT）..."
  ( cd "$PROJ/src" && exec nohup env \
      MANGA_TOKEN="$MANGA_TOKEN" \
      MANGA_BASE="$MANGA_BASE" \
      MANGA_OCR_URL="http://127.0.0.1:$OCR_PORT" \
      MANGA_OUT="$MANGA_OUT" \
      MANGA_OCR_ENGINE="$MANGA_OCR_ENGINE" \
      MANGA_DEVICE="$MANGA_DEVICE" \
      MANGA_LLM_PROVIDER="$MANGA_LLM_PROVIDER" \
      MANGA_LLM_BASE="$MANGA_LLM_BASE" \
      MANGA_LLM_KEY="$MANGA_LLM_KEY" \
      MANGA_LLM_MODEL="$MANGA_LLM_MODEL" \
      MANGA_LLM_GLOSSARY="$MANGA_LLM_GLOSSARY" \
      MANGA_V3_MODEL_DIR="$MANGA_V3_MODEL_DIR" \
      "$PY" webapp.py --host 0.0.0.0 --port "$WEB_PORT" >>"$LOG_DIR/webapp.log" 2>&1 ) &
  echo $! > "$RUN_DIR/webapp.pid"
  wait_http "http://127.0.0.1:$WEB_PORT/api/health?t=$MANGA_TOKEN" 60 "Web 控制台"
}

# ---------- 4. Cloudflare 隧道（可选） ----------
start_tunnel() {
  if alive "$RUN_DIR/tunnel.pid"; then
    echo "  隧道已在运行（pid $(cat "$RUN_DIR/tunnel.pid")）"
    return 0
  fi
  if [ ! -f "$TOKEN_FILE" ]; then
    echo "  跳过隧道：未找到 $TOKEN_FILE（仅本机访问）"
    return 0
  fi
  if ! command -v cloudflared >/dev/null 2>&1; then
    echo "  跳过隧道：未找到 cloudflared（仅本机访问）"
    return 0
  fi
  echo "  启动 cloudflared 隧道 ..."
  ( cd "$PROJ" && exec nohup cloudflared tunnel --no-autoupdate run \
      --token-file "$TOKEN_FILE" >>"$LOG_DIR/tunnel.log" 2>&1 ) &
  echo $! > "$RUN_DIR/tunnel.pid"
  sleep 4
  if alive "$RUN_DIR/tunnel.pid"; then
    echo "  ✓ 隧道进程已起（日志 $LOG_DIR/tunnel.log）"
  else
    echo "  ✗ 隧道进程启动失败，看 $LOG_DIR/tunnel.log" >&2
  fi
}

echo "== 启动 manga-club-translate（本机进程，非 Docker）=="
start_ollama
start_qwenputer
start_ocr
start_web
start_tunnel

echo
echo "== 完成 =="
echo "  本机地址: http://127.0.0.1:$WEB_PORT/?t=$MANGA_TOKEN"
echo "  引擎    : $MANGA_OCR_ENGINE（LLM: $MANGA_LLM_PROVIDER / $MANGA_LLM_MODEL @ $MANGA_LLM_BASE）"
echo "  产物目录: $MANGA_OUT"
if [ -d "$MANGA_V3_MODEL_DIR" ]; then
  echo "  v3 模型 : $MANGA_V3_MODEL_DIR（status: bash deploy/download_v3_models.sh status）"
else
  echo "  v3 模型 : 未下载（engine=v3 需先跑 bash deploy/download_v3_models.sh core）"
fi
echo "  停止    : bash deploy/stop-local.sh"
