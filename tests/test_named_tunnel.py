# -*- coding: utf-8 -*-
"""路径 B 命名隧道脚本的离线单测：注入假 opener，绝不访问真实 API。"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import stat
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
NT = ROOT / "deploy" / "named-tunnel"
spec = importlib.util.spec_from_file_location("setup_tunnel", NT / "setup_tunnel.py")
st = importlib.util.module_from_spec(spec)
spec.loader.exec_module(st)


def resp(payload):
    """造一个能当 context manager 用的假 HTTP 响应。"""
    body = json.dumps(payload).encode("utf-8")

    class R:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return body

    return R()


class FakeCF:
    """记录每次调用，按 (method, path 前缀) 返回预设结果。"""

    def __init__(self, routes):
        self.routes = routes  # list of (method, substring, payload)
        self.calls = []

    def __call__(self, req, timeout=None):
        method = req.get_method()
        url = req.full_url
        self.calls.append((method, url))
        for m, needle, payload in self.routes:
            if m == method and needle in url:
                return resp(payload)
        return resp({"success": False, "errors": [{"message": "no route: " + url}]})

    def ok(self, result):
        return {"success": True, "result": result, "errors": []}


def test_require_account_reports_missing_permission():
    cf = st.Cloudflare("tok", FakeCF([("GET", "/accounts", {"success": True, "result": []})]).__call__)
    with pytest.raises(st.TunnelError) as e:
        st.require_account(cf)
    assert "Cloudflare Tunnel" in str(e.value)
    assert "Zone:DNS:Edit" in str(e.value) or "DNS" in str(e.value)


def test_require_account_ok():
    fake = FakeCF([("GET", "/accounts", {"success": True, "result": [{"id": "acct1"}]})])
    cf = st.Cloudflare("tok", fake)
    assert st.require_account(cf) == "acct1"


def test_require_zone():
    fake = FakeCF([("GET", "/zones", {"success": True, "result": [{"id": "z1"}]})])
    cf = st.Cloudflare("tok", fake)
    assert st.require_zone(cf, "nickchen.dpdns.org") == "z1"


def test_ensure_tunnel_reuses_existing():
    fake = FakeCF([
        ("GET", "/cfd_tunnel", {"success": True, "result": [{"id": "tid9", "name": "manga-club"}]}),
    ])
    cf = st.Cloudflare("tok", fake)
    assert st.ensure_tunnel(cf, "acct1", "manga-club") == "tid9"
    # 复用时不应发起 POST
    assert not any(m == "POST" for m, _ in fake.calls)


def test_ensure_tunnel_creates_when_absent():
    fake = FakeCF([
        ("GET", "/cfd_tunnel", {"success": True, "result": []}),
        ("POST", "/cfd_tunnel", {"success": True, "result": {"id": "tidNew"}}),
    ])
    cf = st.Cloudflare("tok", fake)
    assert st.ensure_tunnel(cf, "acct1", "manga-club") == "tidNew"
    assert any(m == "POST" for m, _ in fake.calls)


def test_plan_dns_keep_when_already_cname():
    rec = {
        "id": "r1", "type": "CNAME", "name": "clu.nickchen.dpdns.org",
        "content": "tid9.cfargotunnel.com", "proxied": True,
    }
    plan = st.plan_dns([rec], "clu.nickchen.dpdns.org", "tid9", True)
    assert plan["action"] == "keep"


def test_plan_dns_replace_a_record():
    rec = {
        "id": "r1", "type": "A", "name": "clu.nickchen.dpdns.org",
        "content": "81.71.157.173", "proxied": False,
    }
    plan = st.plan_dns([rec], "clu.nickchen.dpdns.org", "tid9", True)
    assert plan["action"] == "replace"
    assert plan["content"] == "tid9.cfargotunnel.com"


def test_plan_dns_create_when_missing():
    plan = st.plan_dns([], "clu.nickchen.dpdns.org", "tid9", True)
    assert plan["action"] == "create"


def test_apply_dns_replace_only_touches_one_record():
    fake = FakeCF([
        ("DELETE", "/dns_records/r1", {"success": True, "result": {}}),
        ("POST", "/dns_records", {"success": True, "result": {"id": "r2"}}),
    ])
    cf = st.Cloudflare("tok", fake)
    rec = {"id": "r1", "type": "A", "name": "clu.nickchen.dpdns.org", "content": "1.2.3.4"}
    plan = st.plan_dns([rec], "clu.nickchen.dpdns.org", "tid9", True)
    msg = st.apply_dns(cf, "z1", plan)
    assert "A 记录" in msg or "替换" in msg
    # 只发出 1 个 DELETE + 1 个 POST
    assert len([c for c in fake.calls if c[0] == "DELETE"]) == 1
    assert len([c for c in fake.calls if c[0] == "POST"]) == 1


def test_apply_dns_keep_issues_no_write():
    fake = FakeCF([])
    cf = st.Cloudflare("tok", fake)
    rec = {
        "id": "r1", "type": "CNAME", "name": "clu.nickchen.dpdns.org",
        "content": "tid9.cfargotunnel.com", "proxied": True,
    }
    plan = st.plan_dns([rec], "clu.nickchen.dpdns.org", "tid9", True)
    st.apply_dns(cf, "z1", plan)
    assert fake.calls == []


def test_write_token_permissions_and_content(tmp_path):
    """新版 API 用 tunnel token（JWT 字符串），写成 0600 的单行文件。"""
    token = "eyJhIjoiYWJjIiwidCI6InRpZDkiLCJzIjoic2VjcmV0In0="
    path = st.write_token(token, str(tmp_path / "out"))
    mode = stat.S_IMODE(os.stat(path).st_mode)
    assert mode == 0o600
    assert Path(path).read_text(encoding="utf-8").strip() == token


def test_merge_ingress_keeps_other_hosts():
    """把新域名合并进 ingress 时，原有 hostname（如 clu）必须保留。"""
    existing = [
        {"hostname": "clu.nickchen.dpdns.org", "service": "http://webapp:7860"},
        {"service": "http_status:404"},
    ]
    merged = st.merge_ingress(existing, "clubllm.nickchen.dpdns.org", "http://webapp:7860")
    hosts = [r.get("hostname") for r in merged if r.get("hostname")]
    assert "clu.nickchen.dpdns.org" in hosts
    assert "clubllm.nickchen.dpdns.org" in hosts
    # 404 兜底必须且只能在最后
    assert merged[-1]["service"] == "http_status:404"
    assert sum(1 for r in merged if r.get("service") == "http_status:404") == 1


def test_merge_ingress_replaces_same_host():
    """同一 hostname 重复配置时只保留一条，避免规则冲突。"""
    existing = [
        {"hostname": "clubllm.nickchen.dpdns.org", "service": "http://old:7860"},
        {"hostname": "clubllm.nickchen.dpdns.org", "service": "http://dup:7860"},
    ]
    merged = st.merge_ingress(existing, "clubllm.nickchen.dpdns.org", "http://new:7860")
    rules = [r for r in merged if r.get("hostname") == "clubllm.nickchen.dpdns.org"]
    assert len(rules) == 1
    assert rules[0]["service"] == "http://new:7860"


def test_dry_run_makes_no_write(tmp_path, monkeypatch):
    """--dry-run 时绝不新建隧道、不写凭证、不改 DNS。"""
    routes = [
        ("GET", "/accounts", {"success": True, "result": [{"id": "acct1"}]}),
        ("GET", "/zones", {"success": True, "result": [{"id": "z1"}]}),
        ("GET", "/cfd_tunnel", {"success": True, "result": []}),
        ("GET", "/dns_records", {"success": True, "result": []}),
    ]
    fake = FakeCF(routes)
    RealCF = st.Cloudflare
    monkeypatch.setattr(st, "Cloudflare", lambda token: RealCF(token, fake))
    monkeypatch.setenv("CF_API_TOKEN", "tok")
    args = st.build_parser().parse_args([
        "--out", str(tmp_path / "out"), "--dry-run",
    ])
    assert st.run(args) == 0
    assert not any(m in ("POST", "DELETE", "PUT") for m, _ in fake.calls)
    assert not (tmp_path / "out").exists()


def test_empty_token_fails_early(monkeypatch):
    monkeypatch.delenv("CF_API_TOKEN", raising=False)
    assert st.main([]) == 2  # main 捕获 TunnelError 返回 2
