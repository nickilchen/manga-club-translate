#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""路径 B：用 Cloudflare API 建命名隧道，并把 clu.<zone> 指向它。

设计约束（来自用户明确要求）：
  * 只修改 clu 这一条 DNS 记录，其他记录（尤其根域 A 记录）一律不碰。
  * token 只在运行时从环境变量 CF_API_TOKEN 读取，不写进仓库、不落盘。
  * 幂等：隧道按名字复用，DNS 记录已是目标值就不改。
  * 纯标准库，服务器上 python3 直接可跑，不装任何依赖。

用法：
    export CF_API_TOKEN='<带 Cloudflare Tunnel:Edit + DNS:Edit 的 token>'
    python3 setup_tunnel.py --zone nickchen.dpdns.org --name clu \
        --tunnel manga-club --service http://webapp:8080 --out ./cloudflared

先审计再落地：
    python3 setup_tunnel.py ... --dry-run

权限不足时脚本会明确报错并列出所需权限，不会做半截变更。
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.cloudflare.com/client/v4"

# 生成的目标主机名前缀（脚本只允许改这一条记录）
RECORD_NAME = "clu"


class TunnelError(Exception):
    """人类可读的失败原因，直接打印给用户。"""


class Cloudflare:
    """极薄的 API 客户端。opener 可注入，便于离线单测。"""

    def __init__(self, token: str, opener=None):
        if not token:
            raise TunnelError("CF_API_TOKEN 为空。请先 export 一个带隧道权限的 token。")
        self.token = token
        self.opener = opener or urllib.request.urlopen

    def call(self, method: str, path: str, body=None):
        data = None
        headers = {
            "Authorization": "Bearer " + self.token,
            "Content-Type": "application/json",
        }
        if body is not None:
            data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(API + path, data=data, headers=headers, method=method)
        try:
            with self.opener(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")
            raise TunnelError("API %s %s 返回 HTTP %s: %s" % (method, path, exc.code, detail[:500]))
        except urllib.error.URLError as exc:
            raise TunnelError("API %s %s 网络错误: %s" % (method, path, exc.reason))
        try:
            payload = json.loads(raw)
        except ValueError:
            raise TunnelError("API %s %s 返回的不是 JSON: %s" % (method, path, raw[:200]))
        if not payload.get("success", False):
            errs = "; ".join(
                str(e.get("message", e)) for e in payload.get("errors", [])
            ) or payload.get("messages") or "未知错误"
            raise TunnelError("API %s %s 失败: %s" % (method, path, errs))
        return payload.get("result")


def require_account(cf: Cloudflare) -> str:
    """取 token 可见的账户 id。取不到就明确说明权限问题。"""
    accounts = cf.call("GET", "/accounts")
    if not accounts:
        raise TunnelError(
            "token 看不到任何账户（/accounts 返回空）。\n"
            "  你当前的 token 很可能只有 Zone:DNS:Edit 权限，建不了命名隧道。\n"
            "  请新建一个 token，至少包含这 4 项权限：\n"
            "    Account → Cloudflare Tunnel : Edit\n"
            "    Account → Account Settings   : Read\n"
            "    Zone    → DNS                : Edit\n"
            "    Zone    → Zone               : Read\n"
            "  Account Resources 选 Include = 你的账户，\n"
            "  Zone Resources 选 Include = Specific zone = 你的域名。"
        )
    return accounts[0]["id"]


def require_zone(cf: Cloudflare, zone_name: str) -> str:
    """按域名找 zone id。"""
    path = "/zones?" + urllib.parse.urlencode({"name": zone_name})
    zones = cf.call("GET", path)
    if not zones:
        raise TunnelError("找不到域名 %s，或 token 没有 Zone:Read 权限。" % zone_name)
    return zones[0]["id"]


def ensure_tunnel(cf: Cloudflare, account_id: str, tunnel_name: str) -> str:
    """按名字找隧道，存在则复用，否则新建。返回 tunnel id。"""
    path = "/accounts/%s/cfd_tunnel?%s" % (
        account_id,
        urllib.parse.urlencode({"name": tunnel_name}),
    )
    tunnels = cf.call("GET", path) or []
    for t in tunnels:
        if t.get("name") == tunnel_name:
            return t["id"]
    created = cf.call(
        "POST",
        "/accounts/%s/cfd_tunnel" % account_id,
        {"name": tunnel_name, "config_src": "local"},
    )
    return created["id"]


def fetch_credentials(cf: Cloudflare, account_id: str, tunnel_id: str) -> dict:
    return cf.call(
        "GET", "/accounts/%s/cfd_tunnel/%s/credentials" % (account_id, tunnel_id)
    )


def find_record(cf: Cloudflare, zone_id: str, full_name: str):
    """精确查这一条记录，返回 (记录列表)。绝不影响其他记录。"""
    path = "/zones/%s/dns_records?%s" % (
        zone_id,
        urllib.parse.urlencode({"name": full_name}),
    )
    records = cf.call("GET", path) or []
    return [r for r in records if r.get("name", "").lower() == full_name.lower()]


def plan_dns(records, full_name: str, tunnel_id: str, proxied: bool):
    """给出 clu 记录的变更计划，不执行。"""
    target = "%s.cfargotunnel.com" % tunnel_id
    if not records:
        return {
            "action": "create",
            "type": "CNAME",
            "name": full_name,
            "content": target,
            "proxied": proxied,
            "old": None,
        }
    rec = records[0]
    want_same = (
        rec.get("type") == "CNAME"
        and rec.get("content", "").lower() == target.lower()
        and bool(rec.get("proxied")) == proxied
    )
    if want_same:
        return {"action": "keep", "old": rec}
    return {
        "action": "replace",
        "type": "CNAME",
        "name": full_name,
        "content": target,
        "proxied": proxied,
        "old": rec,
    }


def apply_dns(cf: Cloudflare, zone_id: str, plan: dict) -> str:
    """按计划只改 clu 一条记录。返回动作描述。"""
    action = plan["action"]
    if action == "keep":
        return "已是目标 CNAME，未改动"
    if action == "replace":
        old = plan["old"]
        cf.call("DELETE", "/zones/%s/dns_records/%s" % (zone_id, old["id"]))
    body = {
        "type": plan["type"],
        "name": plan["name"],
        "content": plan["content"],
        "proxied": plan["proxied"],
        "ttl": 1,
    }
    cf.call("POST", "/zones/%s/dns_records" % zone_id, body)
    return "已创建 CNAME" if action == "create" else "已把 A 记录替换为 CNAME"


def write_credentials(creds: dict, out_dir: str) -> str:
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "credentials.json")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, stat.S_IRUSR | stat.S_IWUSR)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(creds, f, indent=2, ensure_ascii=False)
        f.write("\n")
    return path


def write_config(out_dir: str, tunnel_id: str, full_name: str, service: str) -> str:
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "config.yml")
    content = (
        "tunnel: %s\n"
        "credentials-file: /etc/cloudflared/credentials.json\n"
        "ingress:\n"
        "  - hostname: %s\n"
        "    service: %s\n"
        "  - service: http_status:404\n"
    ) % (tunnel_id, full_name, service)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return path


def describe_zone_records(records):
    """只读地列出当前记录，用于 dry-run 审计。"""
    return [
        {
            "type": r.get("type"),
            "name": r.get("name"),
            "content": r.get("content"),
            "proxied": r.get("proxied"),
        }
        for r in records
    ]


def run(args) -> int:
    full_name = "%s.%s" % (args.name, args.zone)
    cf = Cloudflare(os.environ.get("CF_API_TOKEN", "").strip())

    # 1. 权限边界：先确认能看到账户，再找 zone。
    #    这一步失败就整体退出，绝不做半截变更。
    account_id = require_account(cf)
    zone_id = require_zone(cf, args.zone)

    # 2. 隧道：按名字复用或新建。新建属于账户级资源，dry-run 时不执行。
    tunnels = cf.call(
        "GET",
        "/accounts/%s/cfd_tunnel?%s" % (
            account_id,
            urllib.parse.urlencode({"name": args.tunnel}),
        ),
    ) or []
    existing = [t for t in tunnels if t.get("name") == args.tunnel]
    tunnel_id = existing[0]["id"] if existing else None

    # 3. DNS 计划（只针对 clu 这一条）
    records = find_record(cf, zone_id, full_name)
    # dry-run 且隧道还不存在时，用一个占位 id 展示计划形状
    plan_tid = tunnel_id or "<新建隧道的ID>"
    plan = plan_dns(records, full_name, plan_tid, not args.gray)

    print("== 路径 B 命名隧道配置审计 ==")
    print("  zone        : %s (%s)" % (args.zone, zone_id))
    print("  account     : %s" % account_id)
    print("  隧道        : %s (%s)" % (
        args.tunnel,
        tunnel_id if tunnel_id else "不存在，将新建",
    ))
    print("  目标主机名  : %s" % full_name)
    print("  ingress     : %s" % args.service)
    print("  clu 现记录  : %s" % json.dumps(describe_zone_records(records), ensure_ascii=False))
    print("  clu 变更    : %s" % json.dumps(
        {k: v for k, v in plan.items() if k != "old"}, ensure_ascii=False
    ))
    print("  其他记录    : 不读取、不修改")

    if args.dry_run:
        print("\n[dry-run] 以上为计划，未做任何变更。")
        return 0

    # 4. 真正落地
    if not tunnel_id:
        tunnel_id = ensure_tunnel(cf, account_id, args.tunnel)
        print("\n  已新建隧道 %s (%s)" % (args.tunnel, tunnel_id))
    else:
        print("\n  复用已有隧道 %s (%s)" % (args.tunnel, tunnel_id))

    creds = fetch_credentials(cf, account_id, tunnel_id)
    cred_path = write_credentials(creds, args.out)
    cfg_path = write_config(args.out, tunnel_id, full_name, args.service)
    print("  已写凭证 %s (权限 0600)" % cred_path)
    print("  已写配置 %s" % cfg_path)

    # DNS 计划要用真实 tunnel id 重算（dry-run 时用的是占位符）
    plan = plan_dns(records, full_name, tunnel_id, not args.gray)
    result = apply_dns(cf, zone_id, plan)
    print("  DNS: %s" % result)

    print("\n== 完成 ==")
    print("  公网地址: https://%s/" % full_name)
    print("  下一步: 在服务器上 docker compose -f docker-compose.tunnel.yml up -d")
    return 0


def build_parser():
    p = argparse.ArgumentParser(description="路径 B：建命名隧道并把 clu 子域指向它")
    p.add_argument("--zone", default="nickchen.dpdns.org", help="根域名（zone）")
    p.add_argument("--name", default=RECORD_NAME, help="要修改的记录名（默认 clu，脚本只动这一条）")
    p.add_argument("--tunnel", default="manga-club", help="命名隧道名字")
    p.add_argument("--service", default="http://webapp:8080", help="隧道 ingress 指向的本地服务")
    p.add_argument("--out", default="cloudflared", help="凭证与配置输出目录")
    p.add_argument("--gray", action="store_true", help="clu 记录用灰云（DNS only），默认橙云代理")
    p.add_argument("--dry-run", action="store_true", help="只审计计划，不做任何变更")
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.name != RECORD_NAME:
        print(
            "警告: --name=%s 非默认值。本脚本设计上只应改 clu 一条记录。" % args.name,
            file=sys.stderr,
        )
    try:
        return run(args)
    except TunnelError as exc:
        print("\n✗ %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
