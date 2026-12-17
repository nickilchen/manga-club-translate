#!/usr/bin/env bash
# 停止 deploy/start-local.sh 启动的本机进程
set -u

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUN_DIR="$DIR/.run"

stop_one() { # name
  local name="$1" pf="$RUN_DIR/$1.pid" pid
  [ -f "$pf" ] || { echo "  $name 未运行（无 pid 文件）"; return 0; }
  pid="$(cat "$pf" 2>/dev/null || true)"
  if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
    kill "$pid" 2>/dev/null || true
    for _ in $(seq 1 10); do
      kill -0 "$pid" 2>/dev/null || break
      sleep 1
    done
    if kill -0 "$pid" 2>/dev/null; then
      kill -9 "$pid" 2>/dev/null || true
      echo "  $name（pid $pid）已强制结束"
    else
      echo "  $name（pid $pid）已停止"
    fi
  else
    echo "  $name 进程不存在（清理 pid 文件）"
  fi
  rm -f "$pf"
}

echo "== 停止 manga-club-translate 本机进程 =="
stop_one tunnel
stop_one webapp
stop_one ocr
stop_one qwenputer
stop_one ollama
echo "== 完成 =="
