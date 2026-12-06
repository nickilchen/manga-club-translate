#!/usr/bin/env bash
# 一键恢复全部服务并输出公网链接（沙盒休眠/进程被清理后用）
# 用法: bash restart_public.sh
set -u

PROJ=/workspace/manga-club-translate
OCR_DIR=/root/.codebuddy/artifact/2f8a7d30-9c21-4f0b-1d8b-187d44aaf000/work/manga-ocr
TOKEN=$(cat "$PROJ/.token" 2>/dev/null || echo "")
BASE="https://manga18fx.com"   # 真实数据源，免 Cloudflare 校验

if [ -z "$TOKEN" ]; then echo "✗ 读不到 .token"; exit 1; fi

echo "[1/3] OCR 服务 (8000)..."
if curl -sf --max-time 3 http://127.0.0.1:8000/health >/dev/null 2>&1; then
  echo "  已就绪"
else
  ( cd "$OCR_DIR" && setsid nohup env PORT=8000 python3 app.py >/tmp/ocr.log 2>&1 & disown )
  for i in $(seq 1 30); do sleep 2; curl -sf --max-time 3 http://127.0.0.1:8000/health >/dev/null 2>&1 && { echo "  就绪（$((i*2))s）"; break; }; done
  curl -sf --max-time 3 http://127.0.0.1:8000/health >/dev/null 2>&1 || { echo "  ✗ OCR 启动失败，看 /tmp/ocr.log"; exit 1; }
fi

echo "[2/3] webapp (8080, 真实源 $BASE)..."
if curl -sf --max-time 3 "http://127.0.0.1:8080/?t=$TOKEN" >/dev/null 2>&1; then
  echo "  已就绪"
else
  ( cd "$PROJ" && setsid nohup env MANGA_BASE="$BASE" MANGA_TOKEN="$TOKEN" MANGA_OCR_URL="http://127.0.0.1:8000" python3 webapp.py --host 127.0.0.1 --port 8080 >/tmp/webapp.log 2>&1 & disown )
  for i in $(seq 1 15); do sleep 1; curl -sf --max-time 3 "http://127.0.0.1:8080/?t=$TOKEN" >/dev/null 2>&1 && { echo "  就绪（${i}s）"; break; }; done
  curl -sf --max-time 3 "http://127.0.0.1:8080/?t=$TOKEN" >/dev/null 2>&1 || { echo "  ✗ webapp 启动失败，看 /tmp/webapp.log"; exit 1; }
fi

echo "[3/3] Cloudflare 隧道..."
pkill -x cloudflared 2>/dev/null || true   # 只精确匹配进程名，避免误杀 shell
sleep 1
rm -f /tmp/cf.log
setsid nohup /root/bin/cloudflared tunnel --url http://127.0.0.1:8080 --no-autoupdate --protocol http2 >/tmp/cf.log 2>&1 & disown
URL=""
for i in $(seq 1 45); do
  sleep 1
  URL=$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' /tmp/cf.log 2>/dev/null | head -1)
  [ -n "$URL" ] && break
done
if [ -z "$URL" ]; then echo "  ✗ 隧道启动失败，看 /tmp/cf.log"; tail -10 /tmp/cf.log; exit 1; fi
echo "  就绪"

# 等 DNS 生效
for i in $(seq 1 20); do
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 8 "$URL/?t=$TOKEN" 2>/dev/null)
  [ "$code" = "200" ] && break
  sleep 2
done

echo ""
echo "========== 公网链接（每次重启都会变）=========="
echo "$URL/?t=$TOKEN"
echo "==============================================="
echo "口令: $TOKEN"
