#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""漫画源站配置：内置多个站点 + 运行时添加自定义源。

站点地址此前只有全局 `core.BASE` 一个，换站得改环境变量重启。这里把源站做成
可切换的清单：

* 内置 `manga18fx.com`（/manga 路径）与 `manga18.club`（/manhwa 路径）；
* 支持 `MANGA_SOURCES` 环境变量追加（逗号/换行分隔的 URL，或 `名称=URL`）；
* 支持运行时添加/删除自定义源并记忆到产物目录下的 `.sources.json`；
* 切换后由调用方把 base / cdn 写回 `manga18_dl`，所有抓取与下载共用该源。

该模块只维护配置，不发网络请求。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional

BUILTINS: List[Dict[str, Any]] = [
    {
        "id": "manga18club",
        "name": "Manga18 官方",
        "base": "https://manga18.club",
        "cdn": "https://cdn.manga18.club",
        "kind": "manhwa",
        "note": "官方站，/manhwa/ 路径，可能需要人机校验 Cookie",
        "builtin": True,
    },
    {
        "id": "manga18fx",
        "name": "Manga18FX",
        "base": "https://manga18fx.com",
        "cdn": "",
        "kind": "manga",
        "note": "备用源，/manga/ 路径（该域名可能返回 Cloudflare 1034）",
        "builtin": True,
    },
]

_ID_RE = re.compile(r"[^a-z0-9_-]+", re.I)


class SourceError(ValueError):
    """源站配置错误（地址不合法、不存在、重复等）。"""


def normalize_base(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        raise SourceError("源站地址不能为空")
    if not re.match(r"^https?://", raw, re.I):
        raw = "https://" + raw
    p = urllib.parse.urlparse(raw)
    if p.scheme.lower() not in ("http", "https") or not p.netloc:
        raise SourceError(f"源站地址不合法：{url}")
    # 只保留 scheme + host[:port]，忽略末尾斜杠/查询串，避免同站重复注册
    return f"{p.scheme.lower()}://{p.netloc.lower()}".rstrip("/")


def infer_kind(base: str) -> str:
    host = (urllib.parse.urlparse(base).hostname or "").lower()
    if "manga18.club" in host or "manga18club" in host:
        return "manhwa"
    return "manga"


def _clean_id(s: str) -> str:
    s = _ID_RE.sub("-", (s or "").strip().lower()).strip("-")
    return s[:32]


class Registry:
    """源站清单 + 当前选中源。线程安全，配置落盘为 JSON。"""

    def __init__(self, path: Optional[Path] = None, initial_base: str = "") -> None:
        self.path = Path(path) if path else None
        self._lock = threading.RLock()
        self._sources: List[Dict[str, Any]] = []
        self._custom: List[Dict[str, Any]] = []
        self._active = ""
        self.load(initial_base=initial_base)

    # -- 读写 -------------------------------------------------------------
    def load(self, initial_base: str = "") -> None:
        saved: Dict[str, Any] = {}
        if self.path and self.path.is_file():
            try:
                obj = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(obj, dict):
                    saved = obj
            except (OSError, ValueError):
                saved = {}
        custom = [dict(x) for x in saved.get("custom", []) if isinstance(x, dict)]
        env_raw = os.environ.get("MANGA_SOURCES") or ""
        for entry in _parse_env_sources(env_raw):
            custom = _upsert_custom(custom, entry)
        # 与内置源站同地址的不再重复登记（例如 MANGA_SOURCES 又把 fx 写了一遍）
        builtin_bases = {x["base"] for x in BUILTINS}
        custom = [x for x in custom if x.get("base") not in builtin_bases]
        with self._lock:
            self._custom = custom
            self._sources = [dict(x) for x in BUILTINS] + [dict(x) for x in custom]
            self._active = self._pick_active(saved.get("active") or "", initial_base)

    def _pick_active(self, saved: str, initial_base: str) -> str:
        by_id = {s["id"]: s for s in self._sources}
        want_base = normalize_base(initial_base) if initial_base else ""
        env_id = (os.environ.get("MANGA_SOURCE") or "").strip()
        for cand in (env_id, saved):
            if cand and cand in by_id:
                return cand
        if want_base:
            for s in self._sources:
                if s["base"] == want_base:
                    return s["id"]
        return self._sources[0]["id"] if self._sources else ""

    def _save(self) -> None:
        if not self.path:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({
                "active": self._active,
                "custom": self._custom,
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            pass

    # -- 查询 -------------------------------------------------------------
    def items(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(s) for s in self._sources]

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        key = (key or "").strip()
        if not key:
            return None
        try:
            nb = normalize_base(key)
        except SourceError:
            nb = ""
        with self._lock:
            for s in self._sources:
                if s["id"] == key or (nb and s["base"] == nb):
                    return dict(s)
        return None

    def active_item(self) -> Dict[str, Any]:
        with self._lock:
            for s in self._sources:
                if s["id"] == self._active:
                    return dict(s)
            if self._sources:
                return dict(self._sources[0])
            return dict(BUILTINS[0])

    def active_id(self) -> str:
        return self.active_item().get("id", "")

    def base(self) -> str:
        return self.active_item().get("base", "")

    def cdn(self) -> str:
        return self.active_item().get("cdn", "") or ""

    def allowed_bases(self) -> List[str]:
        return [s["base"] for s in self.items()]

    def is_allowed_url(self, url: str) -> bool:
        u = (url or "").strip()
        if not u:
            return False
        try:
            host = (urllib.parse.urlparse(u).hostname or "").lower()
        except ValueError:
            return False
        if not host:
            return False
        for s in self.items():
            for raw in (s.get("base", ""), s.get("cdn", "")):
                try:
                    h = (urllib.parse.urlparse(raw).hostname or "").lower()
                except ValueError:
                    h = ""
                if h and (host == h or host.endswith("." + h)):
                    return True
            # 允许同源图床子域（cdn.<base-host>）
            bh = (urllib.parse.urlparse(s.get("base", "")).hostname or "").lower()
            if bh and host == "cdn." + bh:
                return True
            sid = s.get("id")
            if sid == "manga18fx" and host.endswith("manga18fx.com"):
                return True
        return False

    def snapshot(self) -> Dict[str, Any]:
        active = self.active_item()
        return {"active": active.get("id", ""), "active_base": active.get("base", ""),
                "items": self.items()}

    # -- 修改 -------------------------------------------------------------
    def add(self, name: str, base: str, cdn: str = "", kind: str = "",
            activate: bool = False) -> Dict[str, Any]:
        nb = normalize_base(base)
        nc = normalize_base(cdn) if (cdn or "").strip() else ""
        nm = (name or "").strip() or (urllib.parse.urlparse(nb).hostname or nb)
        kd = (kind or "").strip().lower() or infer_kind(nb)
        if kd not in ("manga", "manhwa"):
            raise SourceError("kind 只能是 manga 或 manhwa")
        with self._lock:
            existing = next((s for s in self._sources if s["base"] == nb), None)
            if existing:
                if existing.get("builtin"):
                    raise SourceError(f"该地址已是内置源站：{existing['name']}")
                raise SourceError(f"源站已存在：{existing['name']}（{nb}）")
            base_id = _clean_id(urllib.parse.urlparse(nb).hostname or nm) or "site"
            sid, i = base_id, 2
            used = {s["id"] for s in self._sources}
            while sid in used:
                sid = f"{base_id}-{i}"
                i += 1
            entry = {
                "id": sid, "name": nm[:40], "base": nb, "cdn": nc,
                "kind": kd, "note": "自定义源站", "builtin": False,
                "created_at": int(time.time()),
            }
            self._custom.append(entry)
            self._sources.append(entry)
            if activate:
                self._active = sid
            self._save()
            return dict(entry)

    def remove(self, sid: str) -> None:
        with self._lock:
            hit = next((s for s in self._sources if s["id"] == sid), None)
            if not hit:
                raise SourceError(f"源站不存在：{sid}")
            if hit.get("builtin"):
                raise SourceError("内置源站不能删除")
            self._custom = [s for s in self._custom if s["id"] != sid]
            self._sources = [s for s in self._sources if s["id"] != sid]
            if self._active == sid:
                self._active = self._sources[0]["id"] if self._sources else ""
            self._save()

    def activate(self, key: str) -> Dict[str, Any]:
        item = self.get(key)
        if not item:
            raise SourceError(f"源站不存在：{key}")
        with self._lock:
            self._active = item["id"]
            self._save()
        return item


def _upsert_custom(custom: List[Dict[str, Any]], entry: Dict[str, Any]) -> List[Dict[str, Any]]:
    try:
        base = normalize_base(entry.get("base", ""))
    except SourceError:
        return custom
    for e in custom:
        if e.get("base") == base:
            return custom
    return custom + [entry]


def _parse_env_sources(raw: str) -> List[Dict[str, Any]]:
    """解析 MANGA_SOURCES：支持 JSON 数组，或逗号/换行分隔的 名称=URL / URL。"""
    text = (raw or "").strip()
    if not text:
        return []
    out: List[Dict[str, Any]] = []
    try:
        obj = json.loads(text)
    except ValueError:
        obj = None
    if isinstance(obj, list):
        for x in obj:
            if isinstance(x, str):
                x = {"base": x}
            if not isinstance(x, dict):
                continue
            try:
                base = normalize_base(str(x.get("base") or x.get("url") or ""))
            except SourceError:
                continue
            nm = str(x.get("name") or x.get("id") or urllib.parse.urlparse(base).hostname or base)
            sid = _clean_id(str(x.get("id") or urllib.parse.urlparse(base).hostname or nm)) or "site"
            out.append({"id": sid, "name": nm[:40], "base": base,
                        "cdn": str(x.get("cdn") or "").strip(),
                        "kind": str(x.get("kind") or infer_kind(base)).lower(),
                        "note": "MANGA_SOURCES", "builtin": False})
        return out
    for part in re.split(r"[,\n;]+", text):
        p = part.strip()
        if not p:
            continue
        if "=" in p and "://" not in p.split("=", 1)[0]:
            name, url = p.split("=", 1)
        else:
            name, url = "", p
        try:
            base = normalize_base(url)
        except SourceError:
            continue
        nm = name.strip() or (urllib.parse.urlparse(base).hostname or base)
        sid = _clean_id(urllib.parse.urlparse(base).hostname or nm) or "site"
        out.append({"id": sid, "name": nm[:40], "base": base, "cdn": "",
                    "kind": infer_kind(base), "note": "MANGA_SOURCES", "builtin": False})
    return out
