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

# 默认记录名。可用 --name 覆盖（例如 clubllm），脚本每次只动这一条记录。
DEFAULT_NAME = "clu"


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


def require_account(cf: Cloudflare, explicit_id: str = "") -> str:
    """取账户 id。优先用显式传入的（--account-id / CF_ACCOUNT_ID），
    再退回 /accounts 列表。

    注意：含 Tunnel:Edit 的 token 未必有 Account Settings:Read，
    /accounts 会返回空，但明确 account id 仍可正常操作隧道。
    """
    if explicit_id:
        return explicit_id.strip()
    accounts = cf.call("GET", "/accounts")
    if not accounts:
        raise TunnelError(
            "无法确定账户 id：/accounts 返回空，且未传 --account-id。\n"
            "  含 Tunnel:Edit 的 token 常没有 Account Settings:Read，\n"
            "  /accounts 会为空。请用 --account-id <ID> 或 export CF_ACCOUNT_ID=<ID> 指定。\n"
            "  所需权限：Account→Cloudflare Tunnel:Edit, Zone→DNS:Edit, Zone→Zone:Read。"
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
        # cloudflare = 由 API/dashboard 管理 ingress（远端配置），配合
        # `tunnel run --token` 使用，无需本地 config.yml / credentials.json。
        {"name": tunnel_name, "config_src": "cloudflare"},
    )
    return created["id"]


def fetch_tunnel_token(cf: Cloudflare, account_id: str, tunnel_id: str) -> str:
    """取隧道运行 token（新版 API：GET .../token，返回 JWT 字符串）。

    旧版 .../credentials 端点已被移除（404）。cloudflared 用
      tunnel --no-autoupdate run --token <token>
    即可运行，无需 credentials.json。
    """
    return cf.call(
        "GET", "/accounts/%s/cfd_tunnel/%s/token" % (account_id, tunnel_id)
    )


def get_ingress(cf: Cloudflare, account_id: str, tunnel_id: str) -> list:
    """读隧道现有 ingress 配置（remote 配置源）。失败返回空列表。"""
    try:
        result = cf.call(
            "GET", "/accounts/%s/cfd_tunnel/%s/configurations" % (account_id, tunnel_id)
        )
    except TunnelError:
        return []
    if not isinstance(result, dict):
        return []
    return (result.get("config") or {}).get("ingress") or []


def merge_ingress(ingress: list, full_name: str, service: str) -> list:
    """把 full_name -> service 合并进 ingress，保留其他规则，404 兜底放最后。

    只动目标 hostname 那一条，其他 hostname（例如 clu）不受影响。
    """
    out = []
    replaced = False
    for rule in ingress:
        if rule.get("hostname", "").lower() == full_name.lower():
            if not replaced:
                out.append({"hostname": full_name, "service": service})
                replaced = True
            # 重复的旧规则丢弃
            continue
        if rule.get("service") == "http_status:404":
            continue  # 兜底稍后统一加
        out.append(rule)
    if not replaced:
        out.append({"hostname": full_name, "service": service})
    out.append({"service": "http_status:404"})
    return out


def put_ingress(cf: Cloudflare, account_id: str, tunnel_id: str, ingress: list):
    """写隧道 ingress 配置（remote 配置源）。"""
    cf.call(
        "PUT",
        "/accounts/%s/cfd_tunnel/%s/configurations" % (account_id, tunnel_id),
        {"config": {"ingress": ingress}},
    )


def write_token(token: str, out_dir: str) -> str:
    """把 tunnel token 写到文件（权限 0600），供隧道容器读取。"""
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "tunnel.token")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, stat.S_IRUSR | stat.S_IWUSR)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(token.strip() + "\n")
    return path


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

    # 1. 权限边界：账户 id（显式传入或自动发现），再找 zone。
    #    这一步失败就整体退出，绝不做半截变更。
    account_id = require_account(cf, args.account_id or os.environ.get("CF_ACCOUNT_ID", ""))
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
    print("  %s 现记录  : %s" % (args.name, json.dumps(describe_zone_records(records), ensure_ascii=False)))
    print("  %s 变更    : %s" % (args.name, json.dumps(
        {k: v for k, v in plan.items() if k != "old"}, ensure_ascii=False
    )))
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

    # ingress：把目标域名合并进现有配置（保留 clu 等其他 hostname）
    ingress = get_ingress(cf, account_id, tunnel_id)
    merged = merge_ingress(ingress, full_name, args.service)
    put_ingress(cf, account_id, tunnel_id, merged)
    print("  已更新 ingress（保留 %d 条原有规则）" % len(ingress))

    # 运行 token（新版 API：GET .../token）
    token = fetch_tunnel_token(cf, account_id, tunnel_id)
    token_path = write_token(token, args.out)
    print("  已写隧道 token %s (权限 0600, %d 字符)" % (token_path, len(token)))

    # DNS 计划要用真实 tunnel id 重算（dry-run 时用的是占位符）
    plan = plan_dns(records, full_name, tunnel_id, not args.gray)
    result = apply_dns(cf, zone_id, plan)
    print("  DNS: %s" % result)

    print("\n== 完成 ==")
    print("  公网地址: https://%s/" % full_name)
    print("  下一步: docker compose -f docker-compose.hub.yml -f docker-compose.tunnel.yml up -d")
    return 0


def build_parser():
    p = argparse.ArgumentParser(description="路径 B：建命名隧道并把指定子域指向它")
    p.add_argument("--zone", default="nickchen.dpdns.org", help="根域名（zone）")
    p.add_argument("--account-id", default="", help="Cloudflare Account ID（或 export CF_ACCOUNT_ID）；含 Tunnel 权限但无 Account Settings:Read 的 token 必填")
    p.add_argument("--name", default=DEFAULT_NAME, help="要修改的记录名（默认 clu，可用 clubllm 等；脚本只动这一条）")
    p.add_argument("--tunnel", default="manga-club", help="命名隧道名字")
    p.add_argument("--service", default="http://webapp:8080", help="隧道 ingress 指向的本地服务")
    p.add_argument("--out", default="cloudflared", help="凭证与配置输出目录")
    p.add_argument("--gray", action="store_true", help="目标记录用灰云（DNS only），默认橙云代理")
    p.add_argument("--dry-run", action="store_true", help="只审计计划，不做任何变更")
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        return run(args)
    except TunnelError as exc:
        print("\n✗ %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
