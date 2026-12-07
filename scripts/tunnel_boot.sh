#!/usr/bin/env bash
# 由 supervisor 拉起：建隧道并把公网链接写入 .public_url
PROJ="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TOKEN=$(cat "$PROJ/.token" 2>/dev/null || echo "")
pkill -x cloudflared 2>/dev/null || true
sleep 1
rm -f /tmp/cf.log "$PROJ/.public_url"
/root/bin/cloudflared tunnel --url http://127.0.0.1:8080 --no-autoupdate --protocol http2 > /tmp/cf.log 2>&1 &
for i in $(seq 1 90); do
  sleep 1
  URL=$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' /tmp/cf.log | head -1)
  [ -n "$URL" ] && break
done
[ -n "$URL" ] && echo "$URL/?t=$TOKEN" > "$PROJ/.public_url"
# 保持脚本前台运行，让 supervisor 能监控；cloudflared 挂了就退出触发重启
wait
