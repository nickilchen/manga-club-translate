#!/usr/bin/env bash
# 下载 v3.2 流水线（engine=v3）所需模型。
#
# 用法：
#   bash deploy/download_v3_models.sh            # 只下必需三个（约 73 MB）
#   bash deploy/download_v3_models.sh all        # 全部（含 Manga-ft/SAM/LaMa/Tri，约 9.5 GB）
#   bash deploy/download_v3_models.sh core ft sam lama   # 按需组合
#   bash deploy/download_v3_models.sh status     # 看模型齐不齐
#
# 模型目录默认 <repo>/src/models/v3，可用 MANGA_V3_MODEL_DIR 覆盖。
# 国内网络默认走 hf-mirror.com 镜像；也可显式指定：
#   MANGA_V3_MIRROR=https://hf-mirror.com bash deploy/download_v3_models.sh all
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJ="$(cd "$DIR/.." && pwd)"
PY="${PYTHON:-python3}"
export MANGA_V3_MODEL_DIR="${MANGA_V3_MODEL_DIR:-$PROJ/src/models/v3}"

if [ "${1:-}" = "status" ]; then
  exec "$PY" "$PROJ/src/manga_v3.py" status
fi
exec "$PY" "$PROJ/src/manga_v3.py" download "${@:-core}"
