#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键巡检 / 拉起 / 发布公网。

对应固定口令：「当前服务情况，如果服务没启动则需要启动发布到公网」

做四件事：
  1. 检查本机 3 个服务（OCR:8000 / Web:8080 / Ollama:11434）是否健康；
  2. 不健康的服务结束进程，交给 supervisord 自动拉起；若未被托管则回退 start-local.sh；
  3. 检查 cloudflared 隧道进程 + 公网健康接口，公网不通则重启隧道重连；
  4. 输出一份状态汇总，全绿退出码 0，否则 1。

用法：
    python3 deploy/ensure_online.py
    bash deploy/ensure_online.sh
"""
from __future__ import annotations

import glob
import json
import os
import signal
import subprocess
import sys
import time
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
PROJ = os.path.dirname(BASE)
TOKEN = os.environ.get("MANGA_TOKEN", "clubllm2024")
PUBLIC = os.environ.get("MANGA_PUBLIC_URL", "https://clubllm.nickchen.dpdns.org")
WEB_PORT = os.environ.get("WEB_PORT", "8080")
OCR_PORT = os.environ.get("OCR_PORT", "8000")
OLLAMA_PORT = os.environ.get("OLLAMA_PORT", "11434")

UA = {"User-Agent": "curl/8.5.0"}


def http_json(url: str, timeout: float = 8.0):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, json.loads(r.read().decode("utf-8", "replace"))


def http_ok(url: str, timeout: float = 8.0) -> bool:
    try:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return 200 <= r.status < 300
    except Exception:
        return False


def find_pids(marker: str) -> list[int]:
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
        if marker in cmd and "ensure_online" not in cmd and "grep" not in cmd:
            out.append(pid)
    return out


def kill_pids(pids: list[int], label: str) -> None:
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
                print("    %s pid %d 未响应 SIGTERM，已强制结束" % (label, pid))
            except ProcessLookupError:
                pass


def wait_for(fn, timeout: float, step: float = 1.5) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if fn():
            return True
        time.sleep(step)
    return fn()


def ensure_service(name: str, marker: str, url: str, timeout: float, start_hint: str) -> tuple[str, str]:
    """返回 (状态, 说明)。状态：ok / restarted / failed"""
    if http_ok(url, 5):
        return "ok", "运行中"
    pids = find_pids(marker)
    if pids:
        # 进程存在但还没监听：可能刚被拉起正在加载模型，先给几秒宽限
        if wait_for(lambda: http_ok(url, 5), 8):
            return "restarted", "进程启动中，已自动恢复"
    print("  [%s] 本机探测失败，尝试拉起 ..." % name)
    if pids:
        print("    结束旧进程 %s，等待 supervisord 自动重启" % pids)
        kill_pids(pids, name)
    else:
        print("    未找到进程，尝试执行 %s" % start_hint)
    ok = wait_for(lambda: http_ok(url, 5), timeout)
    if ok:
        return "restarted", "已重新拉起"
    # 兜底：supervisord 没托管时用 start-local.sh 起
    print("    自动重启未生效，执行 %s 兜底 ..." % start_hint)
    subprocess.run(["bash", os.path.join(BASE, "start-local.sh")],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if wait_for(lambda: http_ok(url, 5), 20):
        return "restarted", "已通过 start-local.sh 拉起"
    return "failed", "启动失败，请查看 /tmp/*.err.log 与 deploy/logs/"


def ensure_tunnel() -> tuple[str, str]:
    pids = find_pids("cloudflared tunnel")
    if pids and http_ok("%s/api/health?t=%s" % (PUBLIC, TOKEN), 10):
        return "ok", "隧道在线（pid %s）" % pids[0]
    print("  [tunnel] 公网不通或隧道进程缺失，重启隧道 ...")
    if not pids:
        pids = []
    else:
        kill_pids(pids, "tunnel")
    time.sleep(2)
    # supervisord 会自动拉起；若 5 秒内没起来，直接起一个
    if not wait_for(lambda: bool(find_pids("cloudflared tunnel")), 8):
        token_file = os.path.join(BASE, "named-tunnel", "cloudflared", "tunnel.token")
        if os.path.exists(token_file):
            subprocess.Popen(
                ["cloudflared", "tunnel", "--no-autoupdate", "run", "--token-file", token_file],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
    ok = wait_for(lambda: http_ok("%s/api/health?t=%s" % (PUBLIC, TOKEN), 10), 40)
    if ok:
        new_pids = find_pids("cloudflared tunnel")
        return "restarted", "隧道已重连（pid %s）" % (new_pids[0] if new_pids else "-")
    return "failed", "公网仍不可达，检查隧道日志 /tmp/tunnel.err.log"


def main() -> int:
    print("== 服务巡检 %s ==" % time.strftime("%Y-%m-%d %H:%M:%S"))
    results: list[tuple[str, str, str]] = []

    results.append(("OCR",) + ensure_service(
        "OCR", " app.py", "http://127.0.0.1:%s/health" % OCR_PORT, 45, "deploy/start-local.sh"))
    results.append(("Ollama",) + ensure_service(
        "Ollama", "ollama serve", "http://127.0.0.1:%s/api/tags" % OLLAMA_PORT, 30, "deploy/start-local.sh"))
    results.append(("Web",) + ensure_service(
        "Web", "webapp.py", "http://127.0.0.1:%s/api/health?t=%s" % (WEB_PORT, TOKEN), 30, "deploy/start-local.sh"))
    results.append(("Tunnel",) + ensure_tunnel())

    # 汇总
    print()
    print("%-8s %-10s %s" % ("组件", "状态", "说明"))
    for name, st, msg in results:
        icon = {"ok": "✅ 正常", "restarted": "🔄 已重启", "failed": "❌ 失败"}.get(st, st)
        print("%-8s %-10s %s" % (name, icon, msg))

    public_ok = http_ok("%s/api/health?t=%s" % (PUBLIC, TOKEN), 10)
    print()
    print("公网地址: %s/?t=%s" % (PUBLIC, TOKEN))
    if public_ok:
        try:
            _, h = http_json("%s/api/health?t=%s" % (PUBLIC, TOKEN), 10)
            flags = {k: (v.get("ok") if isinstance(v, dict) else v)
                     for k, v in h.items() if k != "gpu"}
            print("健康状态: %s" % flags)
            v3 = h.get("v3", {})
            if v3.get("features"):
                print("v3 模型 : %s" % v3["features"])
            print("历史任务: %s" % h.get("jobs", "-"))
        except Exception as exc:
            print("健康详情解析失败: %r" % (exc,))
    else:
        print("公网健康检查: 失败（HTTP 不可达）")

    all_ok = public_ok and all(st != "failed" for _, st, _ in results)
    print()
    print("结论: %s" % ("全部在线，无需处理" if all_ok else "存在异常，请查看上面的失败项"))
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
