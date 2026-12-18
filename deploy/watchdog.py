#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""manga-club-translate 本机服务看门狗。

用途：沙箱休眠/恢复后，进程虽被 supervisord 拉起，但偶发「进程活着、端口不通」
或隧道没重连。本脚本周期探测 4 个组件，连续失败达到阈值就结束对应进程，
由 supervisord 的 autorestart 重新拉起。

用法：
    python3 deploy/watchdog.py            # 常驻（supervisord 托管）
    python3 deploy/watchdog.py --once     # 只检查一轮，打印结果
    python3 deploy/watchdog.py --interval 20
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import signal
import sys
import time
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(BASE, "logs", "watchdog.log")
TOKEN = os.environ.get("MANGA_TOKEN", "clubllm2024")
PUBLIC_URL = os.environ.get("MANGA_PUBLIC_URL", "https://clubllm.nickchen.dpdns.org")
WEB_PORT = os.environ.get("WEB_PORT", "8080")
OCR_PORT = os.environ.get("OCR_PORT", "8000")
OLLAMA_PORT = os.environ.get("OLLAMA_PORT", "11434")

FAIL_THRESHOLD = 3        # 连续失败多少次才重启
PUBLIC_EVERY = 3          # 每 N 轮做一次公网探测（20s × 3 = 60s）
GRACE_SECONDS = 25        # 重启后给进程的恢复时间


def log(msg: str) -> None:
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    line = "%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 2 * 1024 * 1024:
            os.replace(LOG_PATH, LOG_PATH + ".1")
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass
    sys.stdout.write(line)
    sys.stdout.flush()


def http_ok(url: str, timeout: float = 5.0) -> bool:
    try:
        # 显式带 User-Agent：Cloudflare 会把默认的 Python-urllib UA 当爬虫返回 403
        req = urllib.request.Request(url, headers={"User-Agent": "curl/8.5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return 200 <= r.status < 300
    except Exception:
        return False


def find_pids(marker: str) -> list[int]:
    """按 /proc cmdline 匹配进程，排除自己。"""
    out = []
    me = os.getpid()
    for d in glob.glob("/proc/[0-9]*"):
        try:
            pid = int(os.path.basename(d))
        except ValueError:
            continue
        if pid == me:
            continue
        try:
            with open(d + "/cmdline", "rb") as f:
                cmd = f.read().replace(b"\0", b" ").decode("utf-8", "replace")
        except OSError:
            continue
        if marker in cmd and "watchdog.py" not in cmd and "grep" not in cmd:
            out.append(pid)
    return out


def restart_marker(marker: str, label: str) -> None:
    pids = find_pids(marker)
    if not pids:
        log("[%s] 未找到进程，等待 supervisord 拉起" % label)
        return
    log("[%s] 结束进程 %s，交由 supervisord 重启" % (label, pids))
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    time.sleep(2)
    for pid in pids:
        if os.path.exists("/proc/%d" % pid):
            try:
                os.kill(pid, signal.SIGKILL)
                log("[%s] pid %d 未响应 SIGTERM，已强制结束" % (label, pid))
            except ProcessLookupError:
                pass


CHECKS = [
    ("ocr", "app.py", "http://127.0.0.1:%s/health" % OCR_PORT, 5.0),
    ("web", "webapp.py", "http://127.0.0.1:%s/api/health?t=%s" % (WEB_PORT, TOKEN), 8.0),
    ("ollama", "ollama serve", "http://127.0.0.1:%s/api/tags" % OLLAMA_PORT, 5.0),
    # 隧道没有本地 health 端口，用「进程存在 + 公网探测」判断
    ("tunnel", "cloudflared tunnel", None, 10.0),
]


def run_once(state: dict, round_no: int, check_public: bool) -> None:
    now = time.time()
    for name, marker, url, timeout in CHECKS:
        last_restart = state.get(name + "_restart", 0.0)
        if now - last_restart < GRACE_SECONDS:
            continue  # 刚重启过，给它恢复时间
        if name == "tunnel":
            ok = bool(find_pids(marker))
        else:
            ok = http_ok(url, timeout)
        if ok:
            if state.get(name, 0) >= FAIL_THRESHOLD:
                log("[%s] 已恢复" % name)
            state[name] = 0
            continue
        state[name] = state.get(name, 0) + 1
        log("[%s] 探测失败（连续 %d/%d）" % (name, state[name], FAIL_THRESHOLD))
        if state[name] >= FAIL_THRESHOLD:
            restart_marker(marker, name)
            state[name] = 0
            state[name + "_restart"] = now

    if check_public:
        url = "%s/api/health?t=%s" % (PUBLIC_URL, TOKEN)
        if http_ok(url, 12.0):
            if state.get("public", 0) >= FAIL_THRESHOLD:
                log("[public] 公网已恢复")
            state["public"] = 0
        else:
            state["public"] = state.get("public", 0) + 1
            log("[public] 公网探测失败（连续 %d/2）" % state["public"])
            if state["public"] >= 2:
                restart_marker("cloudflared tunnel", "tunnel(公网)")
                state["public"] = 0
                state["tunnel_restart"] = time.time()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--interval", type=int, default=20)
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()

    state: dict = {}
    log("看门狗启动（间隔 %ds，阈值 %d 次）" % (args.interval, FAIL_THRESHOLD))
    round_no = 0
    while True:
        round_no += 1
        try:
            run_once(state, round_no, check_public=(round_no % PUBLIC_EVERY == 0))
        except Exception as exc:  # 看门狗自身不能挂
            log("检查异常: %r" % (exc,))
        if args.once:
            return 0
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main())
