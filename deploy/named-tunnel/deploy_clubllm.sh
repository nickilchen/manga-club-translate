#!/usr/bin/env bash
# 一键把 clubllm.nickchen.dpdns.org 部署到公网（Cloudflare 命名隧道）。
#
# 前提：
#   1. CF_API_TOKEN 含 3 项权限：Account→Cloudflare Tunnel:Edit,
#      Zone→DNS:Edit, Zone→Zone:Read（无需 Account Settings:Read）。
#   2. CF_ACCOUNT_ID：账户 ID（含 Tunnel 权限的 token 常看不到 /accounts，需显式给）。
#   3. 服务器能出网（不需要开任何入站端口），已装 docker + docker compose。
#
# 用法（token 只在当前 shell，不写进任何文件）：
#   export CF_API_TOKEN='<token>'
#   export CF_ACCOUNT_ID='<account id>'
#   export MANGA_TOKEN='<站点访问口令>'
#   bash deploy/named-tunnel/deploy_clubllm.sh
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJ="$(cd "$DIR/../.." && pwd)"

ZONE="${ZONE:-nickchen.dpdns.org}"
NAME="${NAME:-clubllm}"
ACCOUNT_ID="${CF_ACCOUNT_ID:-2f8854abed8b61df698e867ba7181247}"
# 新建独立隧道（remote 配置源，API 管理 ingress）：与现有 clu 隧道完全隔离，
# 不碰 clu 的 ingress / 正在运行的 cloudflared，clubllm 独占一条隧道。
TUNNEL="${TUNNEL:-manga-club-llm}"
SERVICE="${SERVICE:-http://webapp:7860}"
OUT="$DIR/cloudflared"

echo "[1/4] 校验 token + account id"
: "${CF_API_TOKEN:?请先 export CF_API_TOKEN}"
: "$ACCOUNT_ID"

echo "[2/4] 把 ${NAME}.${ZONE} 合并进隧道 ${TUNNEL} 的 ingress + 配 DNS（只动这一条记录）"
python3 "$DIR/setup_tunnel.py" \
  --zone "$ZONE" --account-id "$ACCOUNT_ID" --name "$NAME" \
  --tunnel "$TUNNEL" --service "$SERVICE" --out "$OUT"

echo "[3/4] 起服务（ocr + webapp + cloudflared），不映射任何公网端口"
# cloudflared 官方镜像以 uid 65532 运行；token 文件需归它所有才能读（保持 0600）
chown 65532:65532 "$OUT/tunnel.token" 2>/dev/null || chmod 644 "$OUT/tunnel.token"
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
