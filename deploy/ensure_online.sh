#!/usr/bin/env bash
# 一键巡检/拉起/发布公网（对应口令：当前服务情况，如果服务没启动则需要启动发布到公网）
exec python3 "$(dirname "$0")/ensure_online.py" "$@"
