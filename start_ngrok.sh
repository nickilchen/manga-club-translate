#!/usr/bin/env bash
# 用 ngrok 免费静态域名暴露 webapp（8080），域名永久固定，沙盒重启后重跑即可
# 依赖文件：
#   .ngrok_token   -> ngrok authtoken
#   .ngrok_domain  -> 你的静态域名，如 manga-club.ngrok-free.app
# 用法: bash start_ngrok.sh
set -u

PROJ="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NGROK=/root/bin/ngrok
TOKEN=$(tr -d ' \r\n' < "$PROJ/.ngrok_token" 2>/dev/null || echo "")
DOMAIN=$(tr -d ' \r\n' < "$PROJ/.ngrok_domain" 2>/dev/null || echo "")
APP_TOKEN=$(cat "$PROJ/.token" 2>/dev/null || echo "")

[ -x "$NGROK" ] || { echo "✗ 找不到 ngrok，先运行安装"; exit 1; }
[ -n "$TOKEN" ] || { echo "✗ 缺少 .ngrok_token（ngrok authtoken）"; exit 1; }
[ -n "$DOMAIN" ] || { echo "✗ 缺少 .ngrok_domain（如 manga-club.ngrok-free.app）"; exit 1; }

echo "[1/3] 检查 webapp (8080)..."
if curl -sf --max-time 3 "http://127.0.0.1:8080/?t=$APP_TOKEN" >/dev/null 2>&1; then
  echo "  已就绪"
else
  echo "  未运行，先执行 bash restart_public.sh 拉起后端"
  exit 1
fi

echo "[2/3] 写入 ngrok authtoken..."
"$NGROK" config add-authtoken "$TOKEN" --config "$PROJ/.ngrok.yml" >/dev/null 2>&1 \
  || { echo "  ✗ authtoken 无效"; exit 1; }
echo "  ok"

echo "[3/3] 启动 ngrok 隧道 -> $DOMAIN"
pkill -x ngrok 2>/dev/null || true
sleep 1
rm -f /tmp/ngrok.log
setsid nohup "$NGROK" http 8080 \
  --url "https://$DOMAIN" \
  --config "$PROJ/.ngrok.yml" \
  --log stdout --log-format logfmt \
  > /tmp/ngrok.log 2>&1 & disown

for i in $(seq 1 30); do
  sleep 1
  if grep -qE "started tunnel|url=https://$DOMAIN" /tmp/ngrok.log 2>/dev/null; then break; fi
  if grep -qiE "ERR_NGROK|authentication failed|invalid" /tmp/ngrok.log 2>/dev/null; then
    echo "  ✗ 启动失败："; grep -iE "ERR_NGROK|error" /tmp/ngrok.log | head -5; exit 1
  fi
done

URL="https://$DOMAIN/?t=$APP_TOKEN"
echo "$URL" > "$PROJ/.public_url"
echo
echo "✓ 公网地址（固定，不再变化）："
echo "  $URL"
echo
echo "提示：ngrok 免费版首次访问会出现一次 ngrok 提示页，点「Visit Site」即可。"
