#!/usr/bin/env bash
# 一键把 clubllm.nickchen.dpdns.org 部署到公网（Cloudflare 命名隧道）。
#
# 前提：
#   1. 一个含 4 项权限的新 CF_API_TOKEN（见 README.md 第 1 步）：
#        Account → Cloudflare Tunnel : Edit
#        Account → Account Settings   : Read
#        Zone    → DNS                : Edit
#        Zone    → Zone               : Read
#   2. 服务器能出网（不需要开任何入站端口），已装 docker + docker compose。
#
# 用法（token 只在当前 shell，不写进任何文件）：
#   export CF_API_TOKEN='<新 token>'
#   export MANGA_TOKEN='<站点访问口令>'
#   bash deploy/named-tunnel/deploy_clubllm.sh
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJ="$(cd "$DIR/../.." && pwd)"

ZONE="${ZONE:-nickchen.dpdns.org}"
NAME="${NAME:-clubllm}"
# 独立隧道名：避免复用 clu 的隧道（复用会把 clu 的 ingress 覆盖掉，导致旧站 404）
TUNNEL="${TUNNEL:-manga-club-llm}"
SERVICE="${SERVICE:-http://webapp:8080}"
OUT="$DIR/cloudflared"

echo "[1/4] 校验新 token（需含 Cloudflare Tunnel:Edit 等 4 项权限）"
: "${CF_API_TOKEN:?请先 export CF_API_TOKEN=<新 token>（见 README.md 第 1 步）}"

echo "[2/4] 建隧道 + 把 ${NAME}.${ZONE} 指向它（只改这一条 DNS 记录）"
python3 "$DIR/setup_tunnel.py" \
  --zone "$ZONE" --name "$NAME" --tunnel "$TUNNEL" \
  --service "$SERVICE" --out "$OUT"

echo "[3/4] 起服务（ocr + webapp + cloudflared），不映射任何公网端口"
cd "$PROJ/deploy"
docker compose -f docker-compose.hub.yml up -d
docker compose -f docker-compose.hub.yml -f "$DIR/docker-compose.tunnel.yml" up -d

echo "[4/4] 等待并验证公网"
sleep 8
if curl -fsS "https://${NAME}.${ZONE}/api/health?t=${MANGA_TOKEN:-}" >/dev/null 2>&1; then
  echo "  公网健康检查: OK"
else
  echo "  公网健康检查: 待确认（DNS 生效/隧道启动可能需要几十秒）"
fi
docker ps --format 'table {{.Names}}\t{{.Status}}' | grep -E 'manga-(webapp|ocr|tunnel)' || true

echo ""
echo "完成。打开 https://${NAME}.${ZONE}/?t=<口令>"
echo "隧道容器随 compose 的 restart 策略自动重连，域名永久固定。"
