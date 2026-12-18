#!/usr/bin/env bash
# 路径 B 一键部署：在 7x24 在线的服务器上跑起来，PUBLIC 地址永久固定。
#
# 前提：
#   1. 服务器能出网（不需要开任何入站端口）。
#   2. 已装 docker + docker compose（本脚本会装 cloudflared 二进制作为兜底）。
#   3. 一个带 4 项权限的 Cloudflare API Token，见 README.md。
#
# 用法：
#   cp .env.example .env          # 填 MANGA_TOKEN 等
#   export CF_API_TOKEN='...'     # 只在当前 shell，不写进任何文件
#   bash deploy.sh
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJ="$(cd "$DIR/../.." && pwd)"
cd "$PROJ"

ZONE="${ZONE:-nickchen.dpdns.org}"
NAME="${NAME:-clu}"
TUNNEL="${TUNNEL:-manga-club}"
SERVICE="${SERVICE:-http://webapp:7860}"
OUT="$DIR/cloudflared"

echo "[1/4] 检查 token"
: "${CF_API_TOKEN:?请先 export CF_API_TOKEN（带 Cloudflare Tunnel:Edit 等 4 项权限），见 README.md}"

echo "[2/4] 建隧道 + 配 DNS（只改 $NAME 一条记录）"
python3 "$DIR/setup_tunnel.py" \
  --zone "$ZONE" --name "$NAME" --tunnel "$TUNNEL" \
  --service "$SERVICE" --out "$OUT"

echo "[3/4] 拉起服务（ocr + webapp + cloudflared 容器）"
# 用 hub 镜像版 compose 起 ocr/webapp，再用隧道专用 compose 追加 cloudflared 容器
cd "$PROJ/deploy"
docker compose -f docker-compose.hub.yml up -d
docker compose -f docker-compose.hub.yml -f "$DIR/docker-compose.tunnel.yml" up -d

echo "[4/4] 验证"
sleep 5
curl -fsS "http://127.0.0.1:7860/api/health?t=${MANGA_TOKEN:-}" >/dev/null 2>&1 \
  && echo "  本机 webapp: OK" || echo "  本机 webapp: 待检查（看 docker logs manga-webapp）"
docker ps --format 'table {{.Names}}\t{{.Status}}' | grep -E 'manga-(webapp|ocr|tunnel)' || true

echo ""
echo "完成。打开 https://${NAME}.${ZONE}/ （带 ?t=口令）。"
echo "隧道容器随 compose 的 restart 策略自动重连，域名永久固定。"
echo ""
echo "若不想用容器跑隧道，改装 systemd："
echo "  sudo cp '$DIR/cloudflared.service' /etc/systemd/system/"
echo "  sudo systemctl daemon-reload && sudo systemctl enable --now cloudflared"
