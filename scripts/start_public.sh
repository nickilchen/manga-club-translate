#!/usr/bin/env bash
# 一条命令把网页控制台穿到公网：起服务（带口令）→ 起隧道 → 打印地址
#
#   ./start_public.sh              # 用已有口令（没有就生成）
#   MANGA_TOKEN=abc ./start_public.sh
#
# 前提：本机装了 cloudflared（https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/）
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1

PORT="${PORT:-8080}"
TOKF=".token"

# ---- 口令：没有就生成一个，落到 .token（0600），下次复用 ----
if [ -n "${MANGA_TOKEN:-}" ]; then
  TOKEN="$MANGA_TOKEN"
elif [ -s "$TOKF" ]; then
  TOKEN="$(cat "$TOKF")"
else
  TOKEN="$(python3 -c 'import secrets;print(secrets.token_urlsafe(9))')"
fi
umask 077; printf '%s' "$TOKEN" > "$TOKF"; umask 022

# ---- 找 cloudflared：环境变量 / PATH / 常见安装位置 ----
CF="${CLOUDFLARED:-}"
if [ -z "$CF" ]; then
  for c in cloudflared ./cloudflared /usr/local/bin/cloudflared /usr/bin/cloudflared \
           "$HOME/bin/cloudflared" /opt/homebrew/bin/cloudflared; do
    if command -v "$c" >/dev/null 2>&1; then CF="$(command -v "$c")"; break; fi
  done
fi
[ -z "$CF" ] && { echo "找不到 cloudflared，先装：https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/"; exit 1; }

# ---- 服务：端口没起才起，已起就复用（不打断正在跑的任务） ----
start_web() {
  setsid nohup env MANGA_TOKEN="$TOKEN" python3 src/webapp.py --host 127.0.0.1 --port "$PORT" \
    > /tmp/webapp.log 2>&1 &
  sleep 5
  curl -sS -m 5 -o /dev/null "http://127.0.0.1:$PORT/" || { echo "启动失败，看 /tmp/webapp.log"; exit 1; }
}

if curl -sS -m 3 -o /dev/null "http://127.0.0.1:$PORT/"; then
  # 已经跑着一个，但它认的口令不一定是这次的 —— 先验一下，不认就用新口令重启
  code="$(curl -sS -m 5 -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/?t=$TOKEN")"
  if [ "$code" = "200" ]; then
    bare="$(curl -sS -m 5 -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/")"
    echo "• 控制台已在 :$PORT 跑着，复用"
    [ "$bare" = "200" ] && echo "  ⚠ 它当前没开鉴权，公网暴露前建议用本脚本重启一次"
  else
    echo "• 端口被占但口令对不上，用新口令重启控制台"
    for pid in $(pgrep -f "python3 src/webapp\.py --host"); do kill "$pid" 2>/dev/null; done
    sleep 2
    start_web
  fi
else
  echo "• 启动控制台 :$PORT"
  start_web
fi

# ---- 隧道 ----
echo "• 建立 Cloudflare 隧道…"
rm -f /tmp/cf.log
setsid nohup "$CF" tunnel --url "http://127.0.0.1:$PORT" --no-autoupdate \
  --protocol http2 > /tmp/cf.log 2>&1 &

URL=""
for _ in $(seq 1 40); do
  sleep 1
  URL="$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' /tmp/cf.log | head -1)"
  [ -n "$URL" ] && break
done
[ -z "$URL" ] && { echo "隧道没起来，看 /tmp/cf.log"; tail -20 /tmp/cf.log; exit 1; }

# ---- 等 DNS 生效再报地址（刚建的记录本地常有 NXDOMAIN 负缓存） ----
ok=0
for _ in $(seq 1 20); do
  curl -sS -m 8 -o /dev/null "$URL/" 2>/dev/null && { ok=1; break; }
  sleep 2
done
if [ "$ok" = "0" ]; then
  echo "  ⚠ 域名暂时还解析不出来（Cloudflare 刚建记录 + 本地 DNS 负缓存）。"
  echo "    地址是有效的，等 1 分钟再打开，或把 DNS 换成 1.1.1.1 再试。"
fi

cat <<EOF

  公网地址（临时域名，重启就变）：
    $URL/?t=$TOKEN

  口令：$TOKEN        （存在 $TOKF，别提交到仓库）
  直接开上面这条带 ?t= 的链接即可，之后浏览器会记住 Cookie。

  注意：隧道进程一停/机器一休眠，这个域名就失效。要长期用请建命名隧道。
EOF
