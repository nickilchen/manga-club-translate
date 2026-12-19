#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""网页版控制台：浏览器里选漫画 → 勾话 → 一键汉化 → 直接下载成品。

和 tkinter 那两套界面（`manga18_gui.py` / `unified_gui.py`）的区别只有一个：
**跑在服务器上，用浏览器操作**。所以同一份 `manga_pipeline.py` 被复用，
这里只做三件事：把选漫画/选话变成接口、把长任务丢到后台线程、把产物挂成下载链接。

启动：

    python webapp.py                       # http://127.0.0.1:7860
    python webapp.py --port 9000 --host 0.0.0.0

环境变量：

    MANGA_OUT        产物根目录（默认 ./outputs）
    MANGA_OCR_URL    本地 OCR 服务地址（默认 http://127.0.0.1:8000）
    MANGA_OCR_ENGINE 默认引擎：localmt（本机识别+本机翻译）/ local（外部服务）
                     / llm（本机识别+大模型翻译）/ vision（看图直翻）
    MANGA_DEVICE     auto / cuda / cpu，控制 OCR 与 NLLB 是否走 GPU
    MANGA_LLM_*      大模型接口：PROVIDER / BASE / KEY / MODEL / GLOSSARY

阅读器在 `/reader`，接口在 `/api/library`、`/api/read/*`、`/api/progress`。

安全说明：默认只监听 127.0.0.1。要对外开就自己加认证反代 —— 这个服务没有账号体系，
只靠 MANGA_TOKEN 口令；谁连上谁就能让服务器去下载和跑 OCR。
"""

from __future__ import annotations

import io
import json
import os
import queue
import re
import secrets
import shutil
import sys
import threading
import time
import traceback
import uuid
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import requests
from fastapi import FastAPI, HTTPException, Query, Request
from pydantic import BaseModel
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response

# 魔塔创空间持久化：必须在 manga18_* 模块之前导入——那些模块在 import 时
# 就会读取 MANGA_* 环境变量锁定模型目录，晚一步重定向就失效。本地无
# /mnt/workspace 时本模块自动跳过，行为不变。
import manga_persist  # noqa: F401

import manga18_dl as core
import manga18_translate as tr
import manga_gpu
import manga_pipeline as pipe
import manga_reader as reader
import site_sources
import version as app_version

HERE = Path(__file__).resolve().parent
OUT_DIR = Path(os.environ.get("MANGA_OUT") or (HERE / "outputs")).resolve()
OCR_URL = (os.environ.get("MANGA_OCR_URL") or "http://127.0.0.1:8000").rstrip("/")
# 默认完整离线：本地 OCR 识别 + 本地 NLLB 翻译，不连任何服务/在线接口。
# 可用环境变量切到 ocr（仅识别离线、翻译走在线）或 local（外部 manga-ocr 服务）。
DEFAULT_ENGINE = (os.environ.get("MANGA_OCR_ENGINE") or "localmt").strip().lower()

# 站点地址可换：自建镜像 / 内网反代 / 本地联调都用它（默认就是官方站）
if os.environ.get("MANGA_BASE"):
    core.BASE = os.environ["MANGA_BASE"].rstrip("/")

OUT_DIR.mkdir(parents=True, exist_ok=True)
# 多源站注册表：内置 fx / club + MANGA_SOURCES 环境变量 + 界面自定义，
# 选中项写回 core.BASE / core.CDN，任务创建时再快照到 opts，切换源不影响在跑任务。
SOURCES = site_sources.Registry(OUT_DIR / ".sources.json", initial_base=core.BASE)
core.set_active_source(SOURCES.base(), SOURCES.cdn())

app = FastAPI(title="manga-club-translate", docs_url="/api/docs")


# --------------------------------------------------------------------------
# 访问口令（只在公网暴露时才需要，本机跑不用设）
# --------------------------------------------------------------------------
# 说明：这套东西原本只监听 127.0.0.1，没有任何鉴权。一旦挂到公网隧道上，
# 陌生人就能开任务、吃满 OCR 的 CPU。所以用 MANGA_TOKEN 设一个口令，
# 三种带法都认：?t=xxx、Cookie、X-Manga-Token 头。
TOKEN = (os.environ.get("MANGA_TOKEN") or "").strip()
_COOKIE = "manga_tk"


def _token_ok(req: "Request") -> bool:
    if not TOKEN:
        return True
    got = (req.query_params.get("t") or req.headers.get("x-manga-token")
           or req.cookies.get(_COOKIE) or "")
    return bool(got) and secrets.compare_digest(got, TOKEN)


_LOGIN_HTML = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>需要访问口令</title>
<style>
 body{margin:0;height:100vh;display:flex;align-items:center;justify-content:center;
  background:#f6f7f9;color:#1a1d21;
  font:14px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
 .box{background:#fff;border:1px solid #e3e6ea;border-radius:10px;padding:28px 30px;
  width:340px;box-shadow:0 1px 3px rgba(0,0,0,.04)}
 h1{margin:0 0 6px;font-size:16px;font-weight:600}
 p{margin:0 0 18px;color:#5b636d;font-size:12.5px}
 input{width:100%;padding:9px 11px;border:1px solid #d8dce2;border-radius:7px;font:inherit;
  outline:none}
 input:focus{border-color:#2f6df6;box-shadow:0 0 0 3px #eaf0ff}
 button{margin-top:12px;width:100%;padding:9px;border:0;border-radius:7px;background:#2f6df6;
  color:#fff;font:inherit;font-weight:500;cursor:pointer}
 .err{margin-top:12px;color:#d93a3a;font-size:12.5px;display:none}
</style></head><body>
<form class="box" method="get" action="/">
  <h1>一键汉化 · 需要口令</h1>
  <p>这个控制台开了公网访问，先输入访问口令。</p>
  <input name="t" type="password" placeholder="访问口令" autofocus autocomplete="current-password">
  <button type="submit">进入</button>
  <div class="err">口令不对，再试一次。</div>
</form>
<script>
 if (location.search.includes("t=")) document.querySelector(".err").style.display = "block";
</script>
</body></html>"""


@app.middleware("http")
async def _gate(request: "Request", call_next):
    if _token_ok(request):
        resp = await call_next(request)
        # 地址栏里带进来的口令换成 Cookie：之后翻页、轮询任务都不用再带参数
        if TOKEN and request.query_params.get("t"):
            resp.set_cookie(_COOKIE, TOKEN, max_age=30 * 86400,
                            httponly=True, samesite="lax")
        return resp
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": "需要访问口令"}, status_code=401)
    return HTMLResponse(_LOGIN_HTML, status_code=401)


# --------------------------------------------------------------------------
# 任务
# --------------------------------------------------------------------------
@dataclass
class Job:
    id: str
    url: str
    title: str
    chapters: List[float]
    opts: Dict[str, Any]
    status: str = "queued"          # queued / running / done / failed / stopped
    stage: str = ""
    done: int = 0
    total: int = 0
    error: str = ""
    created: float = field(default_factory=time.time)
    finished: float = 0.0
    report: Dict[str, Any] = field(default_factory=dict)
    _logs: List[str] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    cancel: bool = False

    def log(self, msg: str) -> None:
        line = time.strftime("%H:%M:%S ") + str(msg)
        with self._lock:
            self._logs.append(line)
            if len(self._logs) > 4000:      # 长任务别把内存撑爆
                del self._logs[:1000]

    def logs_since(self, idx: int) -> List[str]:
        with self._lock:
            return self._logs[idx:]

    def log_count(self) -> int:
        with self._lock:
            return len(self._logs)

    def progress(self, stage: str, done: int, total: int) -> None:
        self.stage = stage
        self.done, self.total = done, total

    def as_dict(self, since: int = 0) -> Dict[str, Any]:
        return {
            "id": self.id, "url": self.url, "title": self.title,
            "chapters": self.chapters, "status": self.status,
            "stage": self.stage, "done": self.done, "total": self.total,
            "error": self.error, "report": self.report,
            "elapsed": round((self.finished or time.time()) - self.created, 1),
            "log_index": self.log_count(),
            "logs": self.logs_since(since),
        }


JOBS: Dict[str, Job] = {}
JOBS_LOCK = threading.Lock()
JOBS_FILE = OUT_DIR / ".jobs.json"


def _save_jobs() -> None:
    """把任务元数据落盘。重启服务后「刚才跑过什么、产物在哪」还查得到 ——
    否则一重启就只剩一堆没有出处的文件。日志不存（太长，也没必要）。

    **密钥不落盘**：opts 里可能有 llm_key / api_key / cookie，写进 .jobs.json
    等于把 Key 明文留在磁盘上（还会被打包进备份）。这里统一剥掉，
    反正重启后也不可能拿旧 Key 重跑。
    """
    secret = ("llm_key", "api_key", "cookie")
    with JOBS_LOCK:
        data = [{"id": j.id, "url": j.url, "title": j.title,
                 "chapters": j.chapters,
                 "opts": {k: v for k, v in (j.opts or {}).items() if k not in secret},
                 "status": j.status,
                 "stage": j.stage, "done": j.done, "total": j.total,
                 "error": j.error, "created": j.created, "finished": j.finished,
                 "report": j.report}
                for j in JOBS.values()][-200:]
    try:
        tmp = JOBS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(JOBS_FILE)
    except Exception:  # noqa: BLE001
        pass


def _load_jobs() -> None:
    if not JOBS_FILE.is_file():
        return
    try:
        for d in json.loads(JOBS_FILE.read_text(encoding="utf-8")):
            j = Job(id=d["id"], url=d["url"], title=d["title"],
                    chapters=d.get("chapters") or [], opts=d.get("opts") or {},
                    status=d.get("status") or "done",
                    stage=d.get("stage") or "", done=d.get("done") or 0,
                    total=d.get("total") or 0, error=d.get("error") or "",
                    created=d.get("created") or 0.0,
                    finished=d.get("finished") or 0.0,
                    report=d.get("report") or {})
            JOBS[j.id] = j
    except Exception:  # noqa: BLE001
        pass


_load_jobs()



def _make_options(job: Job) -> pipe.PipelineOptions:
    o = job.opts
    return pipe.PipelineOptions(
        out_dir=OUT_DIR,
        engine=o.get("engine") or DEFAULT_ENGINE,
        mode=o.get("mode") or "overlay",
        local_url=o.get("local_url") or OCR_URL,
        local_hq=bool(o.get("local_hq")),
        local_render=o.get("local_render") or "self",
        ocr_lang=o.get("ocr_lang") or "auto",
        dl_jobs=int(o.get("dl_jobs") or 4),
        tr_jobs=int(o.get("tr_jobs") or 3),
        proxy=o.get("proxy") or "",
        cookie=o.get("cookie") or "",
        source_id=o.get("source_id") or "",
        source_name=o.get("source_name") or "",
        source_base=o.get("source_base") or "",
        source_cdn=o.get("source_cdn") or "",
        source_kind=o.get("source_kind") or "",
        pack_cbz=bool(o.get("pack_cbz", True)),
        merge=bool(o.get("merge", True)),
        keep_images=bool(o.get("keep_images", True)),
        overwrite=bool(o.get("overwrite")),
        no_sfx=bool(o.get("no_sfx")),
        pages=o.get("pages") or "",
        # -- 大模型翻译（engine=llm）--
        llm_provider=o.get("llm_provider") or "",
        llm_base=o.get("llm_base") or "",
        llm_key=o.get("llm_key") or "",
        llm_model=o.get("llm_model") or "",
        llm_temperature=float(o.get("llm_temperature") or 0.3),
        llm_batch=int(o.get("llm_batch") or 24),
        llm_glossary=o.get("llm_glossary") or "",
        llm_context=int(o.get("llm_context") or 8),
        llm_hq=bool(o.get("llm_hq")),
        # -- v3.2 流水线（engine=v3）--
        v3_model_dir=o.get("v3_model_dir") or "",
        v3_render=o.get("v3_render") or "v3",
        v3_sam=bool(o.get("v3_sam", True)),
        v3_lama=bool(o.get("v3_lama", True)),
        v3_ft=bool(o.get("v3_ft", True)),
        v3_translate=o.get("v3_translate") or "auto",
    )


def _run_job(job: Job) -> None:
    job.status = "running"
    job.log(f"《{job.title}》共选中 {len(job.chapters)} 话")
    try:
        opt = _make_options(job)
        p = pipe.Pipeline(opt, log=job.log, on_progress=job.progress,
                          stop_flag=lambda: job.cancel)
        info = p.chapters(job.url)
        picked = [c for c in info.chapters if c.number in set(job.chapters)]
        if not picked:
            raise RuntimeError("选中的话在这本里一话都找不到（站点章节列表可能变了）")
        picked.sort(key=lambda c: c.number)
        rep = p.run(info, picked)
        # 新话已经落盘，立刻让书架/章节缓存失效——否则 15 秒 TTL 内
        # 点「去书架看」还是旧数据，刚翻的话看不到（翻译完自动进书架的关键）。
        reader.invalidate_cache(OUT_DIR)
        job.report = rep.as_dict()
        job.report["files"] = [f for f in _list_outputs(info.title)]
        if rep.stopped:
            job.status = "stopped"
        elif rep.failed_chapters and not rep.ok_chapters:
            job.status = "failed"
            job.error = rep.failed_chapters[0].error or "全部失败"
        else:
            job.status = "done"
            if rep.failed_chapters:
                job.error = f"{len(rep.failed_chapters)} 话失败（其余成功）"
            else:
                warned = [o for o in rep.outcomes if o.ok and o.warning]
                if warned:
                    job.error = "部分完成：" + "；".join(
                        f"第 {core.fmt_chapter_number(o.chapter.number)} 话 {o.warning}"
                        for o in warned[:4])
    except Exception as e:  # noqa: BLE001
        job.status = "failed"
        job.error = f"{type(e).__name__}: {e}"
        job.log("× 任务失败：" + job.error)
        job.log(traceback.format_exc(limit=3))
    finally:
        job.finished = time.time()
        job.log(f"[任务结束] {job.status}")
        _save_jobs()


def _list_outputs(title: str) -> List[Dict[str, Any]]:
    """列出 `中文版/` 里的成品，按名字排序。"""
    root = OUT_DIR / core.safe_name(title) / pipe.DONE_DIR
    if not root.is_dir():
        return []
    out = []
    for f in sorted(root.iterdir()):
        if f.is_file() and f.suffix.lower() in (".cbz", ".zip", ".txt", ".json"):
            out.append({"name": f.name, "size": f.stat().st_size,
                        "rel": str(f.relative_to(OUT_DIR))})
    return out


# --------------------------------------------------------------------------
# 接口
# --------------------------------------------------------------------------
def _pipeline(cookie: str = "", proxy: str = "") -> pipe.Pipeline:
    return pipe.Pipeline(pipe.PipelineOptions(cookie=cookie, proxy=proxy, out_dir=OUT_DIR))


_SITE_CACHE: Dict[str, Any] = {"at": 0.0, "data": {}}


@app.get("/api/health")
def api_health(cookie: str = Query("", description="可选，cf_clearance 之类"),
               proxy: str = Query("", description="可选，HTTP 代理")):
    ocr: Dict[str, Any] = {"url": OCR_URL, "ok": False, "detail": "",
                            "engine": DEFAULT_ENGINE}
    mt_state: Dict[str, Any] = {"ok": False, "detail": "", "offline": False}
    if DEFAULT_ENGINE == "local":
        # 用户显式要用外部 manga-ocr 服务：照旧探活
        try:
            r = requests.get(OCR_URL + "/health", timeout=4)
            if r.ok:
                j = r.json()
                ocr.update(ok=True, detail=j.get("rec_model") or "在线")
            else:
                ocr["detail"] = f"HTTP {r.status_code}"
        except Exception as e:  # noqa: BLE001
            ocr["detail"] = f"{type(e).__name__}: {e}"
    else:
        # 内置 OCR（localmt / ocr）：不连任何服务，只看引擎与模型在不在本机
        try:
            import manga18_ocr as mo
            if not mo.have_engine():
                ocr["detail"] = "内置 OCR 引擎未装（rapidocr-onnxruntime）"
            elif not mo.have_pillow():
                ocr["detail"] = "缺 Pillow（图片处理）"
            else:
                missing = []
                for key in ("korean", "japan"):
                    p = mo.MODEL_DIR / Path(mo.REC_MODELS[key][0]).name
                    if not p.is_file():
                        missing.append(key)
                ocr.update(ok=True,
                           detail=("内置 RapidOCR 就绪 · 模型 " + mo.MODEL_DIR.name +
                                   (" · 待下载：" + "/".join(missing) if missing else " · 全语种就绪")))
                ocr["model_dir"] = str(mo.MODEL_DIR)
                ocr["missing"] = missing
        except Exception as e:  # noqa: BLE001
            ocr["detail"] = f"内置 OCR 检测失败：{type(e).__name__}: {e}"
        # localmt 额外检查本地离线翻译引擎
        if DEFAULT_ENGINE == "localmt":
            try:
                import manga18_local_translate as lt
                deps = lt.have_engine()
                ready = lt.models_ready()
                mt_state = {
                    "ok": bool(deps), "offline": True,
                    "detail": ("离线翻译就绪（NLLB，全语种）" if ready else
                               "离线翻译引擎可用，模型首次翻译时自动下载"),
                    "models_ready": ready, "model_dir": str(lt.MODEL_DIR),
                }
                if not deps:
                    mt_state["detail"] = "缺离线翻译依赖（onnxruntime/tokenizers）"
            except Exception as e:  # noqa: BLE001
                mt_state["detail"] = f"离线翻译检测失败：{type(e).__name__}: {e}"

    site: Dict[str, Any] = {"base": core.BASE, "ok": False, "detail": ""}
    now = time.time()
    ck = (cookie or "") + "|" + (proxy or "")
    if ck != _SITE_CACHE.get("key") or cookie or proxy or now - float(_SITE_CACHE["at"]) > 60:
        try:
            c = core.Client(cookie=cookie, proxy=proxy, timeout=6, retries=1)  # 探活要够快，不能拖住控制台
            html = c.get_text(core.BASE + "/")
            # get_text 已识别 Cloudflare 挑战页/Error 1034 并抛错；能到这里的才算真通
            site.update(ok=True, detail=f"{len(html)} 字节")
            site["mode"] = "curl_cffi" if getattr(c, "_curl_mod", None) is not None else "urllib"
        except core.SiteError as e:
            site["detail"] = " · ".join(x.strip() for x in str(e).splitlines() if x.strip())[:300]
        except Exception as e:  # noqa: BLE001
            site["detail"] = f"{type(e).__name__}: {e}"
        _SITE_CACHE.update(at=now, key=ck, data=site)
    else:
        site = dict(_SITE_CACHE["data"])

    fonts_ok = True
    font = ""
    try:
        font = str(tr.find_cjk_font())
    except Exception:  # noqa: BLE001
        fonts_ok = False
    return {"ocr": ocr, "mt": mt_state, "site": site, "out_dir": OUT_DIR.name,
            "font": font, "fonts_ok": fonts_ok,
            "gpu": manga_gpu.report(), "llm": _llm_state(), "v3": _v3_state(),
            "jobs": len(JOBS)}


def _v3_state() -> Dict[str, Any]:
    """v3.2 流水线就绪状态：模型目录、缺哪些模型、哪些增强特性可用。"""
    try:
        import manga_v3
        eng = manga_v3.V3Engine(manga_v3.V3Options(
            model_dir=os.environ.get("MANGA_V3_MODEL_DIR") or ""))
        st = eng.status()
        return {"ok": st["ok"], "detail": st["detail"],
                "model_dir": st["model_dir"], "missing": st["missing"],
                "missing_optional": st["missing_optional"],
                "features": st["features"]}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "detail": f"v3 模块异常：{type(e).__name__}: {e}",
                "model_dir": "", "missing": [], "missing_optional": [],
                "features": {}}


def _llm_state() -> Dict[str, Any]:
    """大模型配置状态。只看本机配置，不发请求（健康检查要快）。"""
    try:
        import manga_llm
        cfg = manga_llm.load_config({}, provider=os.environ.get("MANGA_LLM_PROVIDER") or "")
        ok = bool(cfg.base and cfg.model and (cfg.key or cfg.is_local))
        if ok:
            detail = f"{cfg.model} @ {cfg.base}" + ("（本机）" if cfg.is_local else "")
        elif not cfg.base:
            detail = "还没配置接口地址（设置 → 大模型）"
        elif not cfg.model:
            detail = "还没填模型名"
        else:
            detail = "还没填 API Key"
        return {"ok": ok, "detail": detail, "base": cfg.base, "model": cfg.model,
                "key_set": bool(cfg.key), "local": cfg.is_local}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "detail": f"大模型模块异常：{type(e).__name__}: {e}"}


# -- 多源站管理 --------------------------------------------------------
def _switch_source(item: Dict[str, Any]) -> None:
    core.set_active_source(item.get("base") or "", item.get("cdn") or "")
    # 三个缓存都按 base 分键，但切换后旧源的结果不该继续展示 / 命中
    pipe.BROWSE.clear()
    pipe.CHAPTERS.clear()
    _COVER_CACHE.clear()


@app.get("/api/sources")
def api_sources():
    return SOURCES.snapshot()


@app.post("/api/sources/active")
async def api_sources_active(payload: dict):
    key = str(payload.get("id") or payload.get("base") or "").strip()
    if not key:
        raise HTTPException(400, "缺少源站 id")
    try:
        item = SOURCES.activate(key)
    except site_sources.SourceError as e:
        raise HTTPException(404, str(e))
    _switch_source(item)
    return {"ok": True, **SOURCES.snapshot()}


@app.post("/api/sources")
async def api_sources_add(payload: dict):
    try:
        item = SOURCES.add(
            name=str(payload.get("name") or ""),
            base=str(payload.get("base") or payload.get("url") or ""),
            cdn=str(payload.get("cdn") or ""),
            kind=str(payload.get("kind") or ""),
            activate=bool(payload.get("activate", False)))
    except site_sources.SourceError as e:
        raise HTTPException(400, str(e))
    if item.get("id") == SOURCES.active_id():
        _switch_source(item)
    return {"ok": True, "item": item, **SOURCES.snapshot()}


@app.delete("/api/sources/{sid}")
def api_sources_del(sid: str):
    was_active = sid == SOURCES.active_id()
    try:
        SOURCES.remove(sid)
    except site_sources.SourceError as e:
        raise HTTPException(400, str(e))
    if was_active:
        _switch_source(SOURCES.active_item())
    return {"ok": True, **SOURCES.snapshot()}


@app.get("/api/search")
def api_search(q: str, limit: int = 24, cookie: str = "", proxy: str = ""):
    try:
        return {"items": _pipeline(cookie, proxy).search(q, limit=limit)}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"搜索失败：{e}")


@app.get("/api/browse")
def api_browse(page: int = 1, cookie: str = "", proxy: str = ""):
    """站点列表，按页取。命中缓存不打站点，也不会因为连点把请求打爆。"""
    try:
        return _pipeline(cookie, proxy).browse_page(page)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"列表拉取失败：{e}")


def _cover_proxy_url(url: str, cookie: str = "", proxy: str = "") -> str:
    if not url:
        return ""
    return ("/api/cover?url=" + quote(url, safe="")
            + "&cookie=" + quote(cookie or "", safe="")
            + "&proxy=" + quote(proxy or "", safe=""))


def _manga_payload(info: core.MangaInfo, cookie: str = "", proxy: str = "") -> Dict[str, Any]:
    """章节列表 + 源站预览所需信息（封面走代理、简介、来源站点）。"""
    src = SOURCES.active_item()
    cover = getattr(info, "cover", "") or ""
    chapters = info.chapters or []
    return {
        "title": info.title, "url": info.url,
        "slug": getattr(info, "slug", "") or "",
        "cover": cover,
        "cover_proxy": _cover_proxy_url(cover, cookie, proxy),
        "description": getattr(info, "description", "") or "",
        "total": len(chapters),
        "declared": getattr(info, "declared_chapters", 0) or 0,
        "first": chapters[0].label if chapters else "",
        "latest": chapters[-1].label if chapters else "",
        "source": {
            "id": src.get("id") or "",
            "name": src.get("name") or "",
            "base": src.get("base") or "",
            "kind": src.get("kind") or "",
        },
        "chapters": [{"number": c.number, "label": c.label, "url": c.url}
                     for c in chapters],
    }


@app.get("/api/chapters")
def api_chapters(url: str, cookie: str = "", proxy: str = ""):
    try:
        info = _pipeline(cookie, proxy).chapters(url)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"章节拉取失败：{e}")
    return _manga_payload(info, cookie, proxy)


@app.get("/api/preview/manga")
def api_preview_manga(url: str, cookie: str = "", proxy: str = ""):
    """源站漫画预览：封面 / 简介 / 章节范围，不下载任何图片。"""
    try:
        info = _pipeline(cookie, proxy).chapters(url)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"源站预览失败：{e}")
    return _manga_payload(info, cookie, proxy)


@app.post("/api/jobs")
async def api_create_job(payload: dict):
    url = (payload.get("url") or "").strip()
    chapters = payload.get("chapters") or []
    if not url:
        raise HTTPException(400, "缺少漫画地址")
    if not chapters:
        raise HTTPException(400, "一话都没选")
    nums = sorted({float(n) for n in chapters})
    opts = dict(payload.get("opts") or {})
    src = SOURCES.active_item()
    # 源站信息快照进任务：用户中途切源也不影响这一单的下载地址与产物映射
    opts.setdefault("source_id", src.get("id") or "")
    opts.setdefault("source_name", src.get("name") or "")
    opts.setdefault("source_base", src.get("base") or "")
    opts.setdefault("source_cdn", src.get("cdn") or "")
    opts.setdefault("source_kind", src.get("kind") or "")
    job = Job(id=uuid.uuid4().hex[:10], url=url,
              title=(payload.get("title") or url).strip(),
              chapters=nums, opts=opts)
    with JOBS_LOCK:
        JOBS[job.id] = job
    threading.Thread(target=_run_job, args=(job,), daemon=True,
                     name=f"job-{job.id}").start()
    return {"id": job.id}


@app.get("/api/jobs/{jid}")
def api_job(jid: str, since: int = 0):
    job = JOBS.get(jid)
    if not job:
        raise HTTPException(404, "任务不存在")
    return job.as_dict(since=since)


@app.post("/api/jobs/{jid}/stop")
def api_stop(jid: str):
    job = JOBS.get(jid)
    if not job:
        raise HTTPException(404, "任务不存在")
    job.cancel = True
    job.log("收到停止请求，当前这页做完就停…")
    return {"ok": True}


@app.get("/api/jobs/{jid}/files")
def api_job_files(jid: str):
    job = JOBS.get(jid)
    if not job:
        raise HTTPException(404, "任务不存在")
    return {"files": _list_outputs(job.title)}


# -- 产物 --------------------------------------------------------------
def _safe(rel: str) -> Path:
    p = (OUT_DIR / rel).resolve()
    base = OUT_DIR.resolve()
    if p != base and base not in p.parents:
        raise HTTPException(403, "路径越界")
    return p


def _disposition(name: str) -> str:
    """中文文件名必须走 RFC 5987。

    HTTP 头只能放 latin-1，`filename="中文版.zip"` 会直接把 Starlette 的
    响应头编码打崩（500）。所以给一个 ASCII 兜底名，再用 filename* 带上真名 ——
    现代浏览器认 filename*，下载下来就是中文。
    """
    ascii_name = re.sub(r"[^A-Za-z0-9._-]+", "_", name) or "download"
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name)}"


@app.get("/api/download")
def api_download(rel: str):
    p = _safe(rel)
    if not p.is_file():
        raise HTTPException(404, "文件不存在")
    return FileResponse(p, headers={"Content-Disposition": _disposition(p.name)})


@app.get("/api/zip/{jid}")
def api_zip(jid: str):
    """把这次任务产出的 `中文版/` 整个打成 zip 下载。"""
    job = JOBS.get(jid)
    if not job:
        raise HTTPException(404, "任务不存在")
    root = OUT_DIR / core.safe_name(job.title) / pipe.DONE_DIR
    if not root.is_dir():
        raise HTTPException(404, "还没有产物")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        for f in sorted(root.rglob("*")):
            if f.is_file():
                z.write(f, f.relative_to(root).as_posix())
    buf.seek(0)
    name = f"{core.safe_name(job.title)}-中文版.zip"
    return Response(buf.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": _disposition(name)})


@app.get("/api/pages")
def api_pages(url: str, chapter: float = 0, title: str = "", cookie: str = "", proxy: str = ""):
    """预览：列出某话已汉化的页（没汉化就列原图）。"""
    t = core.safe_name(title) if title else ""
    if not t:
        try:
            info = _pipeline(cookie, proxy).chapters(url)
            t = core.safe_name(info.title)
            title = info.title
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, f"取漫画名失败：{e}")
    folder = None
    base = OUT_DIR / t
    if base.is_dir():
        for d in base.iterdir():
            if d.is_dir() and d.name.startswith("Chapter") and chapter and \
                    abs((_num(d.name) or -1) - chapter) < 1e-6:
                folder = d
                break
    if folder is None:
        raise HTTPException(404, "这一话还没下载")
    zh = folder / tr.OUT_DIR_NAME
    src = zh if zh.is_dir() else folder
    pages = sorted([f for f in src.iterdir()
                    if f.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp")])
    return {"title": t, "chapter": chapter, "translated": zh.is_dir(),
            "pages": [{"name": f.name, "rel": str(f.relative_to(OUT_DIR))}
                      for f in pages]}


def _num(name: str) -> Optional[float]:
    tail = name.replace("Chapter", "").strip().split()[0] if name else ""
    try:
        return float(tail)
    except Exception:  # noqa: BLE001
        return None


@app.get("/api/img")
def api_img(rel: str):
    p = _safe(rel)
    if not p.is_file():
        raise HTTPException(404, "图片不存在")
    return FileResponse(p)


# --------------------------------------------------------------------------
# 在线阅读
# --------------------------------------------------------------------------
# 前端是独立页面 reader.html（书架 + 阅读器），接口都在这儿。
# 三件事分开：本地书架（已汉化的）、站点直读（不下载）、图片代理（防盗链）。

@app.get("/reader", response_class=HTMLResponse)
def reader_page():
    f = HERE / "reader.html"
    if not f.is_file():
        return HTMLResponse("<h1>reader.html 丢了</h1>", status_code=500)
    return HTMLResponse(f.read_text(encoding="utf-8"))


@app.get("/api/library")
def api_library(fresh: bool = False):
    """书架：产物目录里所有漫画 + 阅读进度。fresh=1 跳过缓存强制重扫。"""
    if fresh:
        reader.invalidate_cache(OUT_DIR)
    try:
        items = reader.scan_library(OUT_DIR, use_cache=not fresh)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"书架扫描失败：{e}")
    prog = reader.read_progress(OUT_DIR).get("items", {})
    for it in items:
        it["progress"] = prog.get(it["title"])
    return {"items": items, "out_dir": str(OUT_DIR),
            "progress": prog, "cache": reader.cache_stats()}


@app.post("/api/library/refresh")
def api_library_refresh():
    """清掉书架/章节缓存，让刚写完的新话立即可见。"""
    reader.invalidate_cache(OUT_DIR)
    return {"ok": True}


@app.get("/api/library/{title}")
def api_library_detail(title: str):
    try:
        data = reader.manga_detail(OUT_DIR, title)
    except reader.ReaderError as e:
        raise HTTPException(404, str(e))
    prog = reader.read_progress(OUT_DIR).get("items", {})
    data["progress"] = prog.get(data["title"])
    return data


@app.get("/api/read/chapter")
def api_read_chapter(title: str, chapter: float, variant: str = "zh"):
    """某一话的页清单。variant=zh 优先译文，src 强制原文。"""
    try:
        return reader.chapter_pages(OUT_DIR, title, chapter, variant=variant)
    except reader.ReaderError as e:
        raise HTTPException(404, str(e))


# -- 书架管理（删除 / 重命名）-------------------------------------------
class RenameBody(BaseModel):
    title: str


@app.delete("/api/library/{title}/chapter/{chapter}")
def api_delete_chapter(title: str, chapter: float):
    """删掉某一话（原图 + 译文）。"""
    try:
        reader.delete_chapter(OUT_DIR, title, chapter)
    except reader.ReaderError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.delete("/api/library/{title}")
def api_delete_manga(title: str):
    """删掉整部漫画（含所有话）。"""
    try:
        reader.delete_manga(OUT_DIR, title)
    except reader.ReaderError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.post("/api/library/{title}/rename")
def api_rename_manga(title: str, body: RenameBody):
    """给漫画改名。"""
    try:
        new = reader.rename_manga(OUT_DIR, title, body.title)
    except reader.ReaderError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "title": new}


@app.get("/api/read/online")
def api_read_online(url: str, cookie: str = "", proxy: str = ""):
    """在线直读：解析站点章节页，返回经代理的图片地址（不落盘）。"""
    try:
        data = reader.online_chapter(url, cookie=cookie, proxy=proxy)
    except core.SiteError as e:
        raise HTTPException(502, str(e).splitlines()[0])
    except reader.ReaderError as e:
        raise HTTPException(400, str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"解析失败：{type(e).__name__}: {e}")
    return data


@app.get("/api/proxy")
def api_proxy(u: str, referer: str = "", cookie: str = ""):
    """图片代理：站点内页图有防盗链，浏览器直连会 403，只能服务端代取。

    只放行图片、只放行公网地址（见 manga_reader.check_url），不当开放代理用。
    """
    try:
        data, ctype = reader.fetch_image(
            u, referer=referer or (core.BASE + "/"), cookie=cookie)
    except reader.ReaderError as e:
        raise HTTPException(400, str(e))
    return Response(content=data, media_type=ctype,
                    headers={"Cache-Control": "public, max-age=86400",
                             "X-Cache": "mem"})


@app.get("/api/progress")
def api_progress_get():
    return reader.read_progress(OUT_DIR)


@app.post("/api/progress")
async def api_progress_set(payload: dict):
    title = (payload.get("title") or "").strip()
    if not title:
        raise HTTPException(400, "缺少漫画名")
    try:
        item = reader.save_progress(OUT_DIR, title,
                                    float(payload.get("chapter") or 1),
                                    int(payload.get("page") or 1),
                                    int(payload.get("total") or 0))
    except (reader.ReaderError, ValueError) as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "item": item}


# --------------------------------------------------------------------------
# 系统 / 大模型
# --------------------------------------------------------------------------
@app.get("/api/system")
def api_system():
    """设备与引擎清单：GPU、大模型预设、阅读缓存。设置页和排障都看这个。"""
    try:
        import manga_llm
        # presets 展示的地址/模型要反映环境变量覆盖后的实际值（Docker 里把
        # ollama 设成 http://ollama:11434/v1），否则前端选中本机 provider 时
        # 会把 preset 的 127.0.0.1 回填进表单，提交后又变回连自己。
        # 只覆盖当前生效的 provider，其余保持各自 preset，避免全局 env 把
        # deepseek 等也改成 ollama 地址。
        active = (os.environ.get("MANGA_LLM_PROVIDER") or "").strip().lower()
        presets = []
        for p in manga_llm.PROVIDERS.values():
            base, model = p.base, p.model
            if p.key == active:
                resolved = manga_llm.load_config({}, provider=p.key)
                base = resolved.base or p.base
                model = resolved.model or p.model
            presets.append({"key": p.key, "label": p.label,
                            "base": base, "model": model,
                            "vision": p.vision, "local": p.local,
                            "note": p.note, "keys_url": p.keys_url})
    except Exception:  # noqa: BLE001
        presets = []
    return {
        "version": app_version.VERSION,
        "app_name": app_version.APP_NAME,
        # 前端据此设置引擎下拉框的默认值。CPU webapp 镜像不自带本机 OCR/翻译
        # 引擎（compose 里 MANGA_OCR_ENGINE=local），必须默认走外部服务，
        # 否则表单带着硬编码的 localmt 提交，直接报「缺 manga18_ocr.py」。
        "default_engine": DEFAULT_ENGINE,
        "gpu": manga_gpu.report(),
        "llm": _llm_state(),
        "v3": _v3_state(),
        "presets": presets,
        "engines": ["localmt", "llm", "vision", "ocr", "local", "umi", "paddle", "ppocr", "v3"],
        "reader": reader.cache_stats(),
        "out_dir": str(OUT_DIR),
        "site": core.BASE,
        "python": sys.version.split()[0],
    }


@app.post("/api/llm/test")
async def api_llm_test(payload: dict):
    """真连一次大模型：验证地址/Key/模型名。界面「测试连接」用它。"""
    try:
        import manga_llm
    except ImportError as e:
        raise HTTPException(500, f"缺 manga_llm.py：{e}")
    cfg = manga_llm.load_config(
        {k: payload.get(k) for k in
         ("provider", "base", "key", "model", "temperature", "glossary", "proxy")},
        provider=payload.get("provider") or "")
    client = manga_llm.LLMClient(cfg)
    try:
        info = client.probe()
    except manga_llm.LLMError as e:
        return JSONResponse({"ok": False, "detail": str(e),
                             "base": cfg.base, "model": cfg.model}, status_code=200)
    return {"ok": True, **info}


# 封面代理：浏览器无法直连 manga18fx.com 这类站点时，
# 由服务端取图再回传。带内存缓存，避免每次翻页都打站点。
_COVER_CACHE: Dict[str, tuple] = {}


def _img_ctype(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return "application/octet-stream"


@app.get("/api/cover")
def api_cover(url: str, cookie: str = "", proxy: str = ""):
    """代理站点封面图给浏览器，绕开境外站直连/防盗链问题。"""
    # 安全：只代理已登记源站（含各自 CDN）的图片，绝不当开放代理用
    if not SOURCES.is_allowed_url(url):
        raise HTTPException(400, "只允许代理已配置源站的图片")
    now = time.time()
    hit = _COVER_CACHE.get(url)
    if hit and now - hit[0] < 3600:
        data, ctype = hit[1], hit[2]
    else:
        try:
            c = core.Client(cookie=cookie, proxy=proxy, timeout=12, base=core.BASE)
            data = c.get_image(url, referer=core.BASE + "/")
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, f"封面拉取失败：{e}")
        ctype = _img_ctype(data)
        _COVER_CACHE[url] = (now, data, ctype)
    return Response(content=data, media_type=ctype,
                    headers={"Cache-Control": "public, max-age=3600"})


@app.get("/", response_class=HTMLResponse)
def index():
    f = HERE / "webui.html"
    if not f.is_file():
        return HTMLResponse("<h1>webui.html 丢了</h1>", status_code=500)
    return HTMLResponse(f.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------
# 模型管理：列清单 / 选择性下载 / 查进度
# --------------------------------------------------------------------------
# 下载源配置：HF / 魔塔国际 / 魔塔国内 / 智能。运行时可切换，下载 worker 读取。
@app.get("/api/models/source")
def api_models_source():
    import model_sources as ms
    return ms.source_info()


@app.post("/api/models/source")
async def api_models_source_set(payload: dict):
    import model_sources as ms
    value = str(payload.get("source") or "").strip()
    pref = ms.normalize_source(value)
    if value and pref == ms.AUTO and value.lower() not in ("auto", "智能", "自动", "default"):
        raise HTTPException(400, f"未知下载源：{value}")
    os.environ["MANGA_MODEL_SOURCE"] = pref
    return ms.source_info()


# 模型清单（id -> 中文名、说明、预估大小、归属模块）。前端据此渲染勾选项。
MODEL_CATALOG: List[Dict[str, Any]] = [
    {"id": "nllb", "name": "离线翻译模型（NLLB-200）",
     "desc": "英/日/韩 → 中文，本机翻译不联网。约 871 MB，首次翻译必需。",
     "size": 871_000_000, "kind": "translate", "files": 5},
    {"id": "ocr_korean", "name": "韩文识别模型（PP-OCRv4）",
     "desc": "识别韩文漫画文字。约 23 MB，翻韩漫时需要。",
     "size": 24_067_780, "kind": "ocr", "lang": "korean"},
    {"id": "ocr_japan", "name": "日文识别模型（PP-OCRv4）",
     "desc": "识别日文漫画文字。约 9.3 MB，翻日漫时需要。",
     "size": 9_753_335, "kind": "ocr", "lang": "japan"},
    {"id": "ocr_latin", "name": "拉丁字母识别模型（PP-OCRv3）",
     "desc": "识别英/法/德/西等拉丁字母漫画文字。中英已内置，此项可选。",
     "size": 8_000_000, "kind": "ocr", "lang": "latin"},
    # ---- v3.2 流水线（engine=v3）：核心三个是必需，其余可选（缺了自动降级）----
    {"id": "v3_det", "name": "v3 · 布局检测 RT-DETR-v2 int8",
     "desc": "找气泡 / 气泡内文字 / 气泡外艺术字框（ogkalu）。v3 流水线必需。",
     "size": 43_800_000, "kind": "v3"},
    {"id": "v3_md", "name": "v3 · 行分割 DBNet（manga_det_v0.2）",
     "desc": "气泡内切文本行、text_free 找词框，也用于擦除时定位字形。v3 必需。",
     "size": 1_800_000, "kind": "v3"},
    {"id": "v3_qota", "name": "v3 · 气泡 OCR Qota-OCR",
     "desc": "气泡内韩文识别（ONNX CTC，带词间空格）。v3 必需。",
     "size": 27_000_000, "kind": "v3"},
    {"id": "v3_ft", "name": "v3 · 艺术字 / 拟声词 OCR（Manga-ft v1.1）",
     "desc": "PaddleOCR-VL 微调 VLM，读气泡外拟声词与艺术字。可选：缺了回退 Qota。",
     "size": 1_636_000_000, "kind": "v3"},
    {"id": "v3_sam", "name": "v3 · 字形级分割 SAM ViT-B",
     "desc": "只圈出拟声词字形像素，保护底下插画。可选：缺了回退墨迹 mask。",
     "size": 375_000_000, "kind": "v3"},
    {"id": "v3_lama", "name": "v3 · 背景修复 LaMa（ONNX）",
     "desc": "补全擦除后的插画背景（带颜色校正）。可选：缺了回退 OpenCV TELEA。",
     "size": 208_000_000, "kind": "v3"},
    {"id": "v3_tri", "name": "v3 · 翻译 Tri-1.8B（本机）",
     "desc": "v3.2 原方案翻译模型。可选：站点一般直接用 LLM / NLLB，不需要它。",
     "size": 7_237_000_000, "kind": "v3"},
]

# 下载任务状态（单任务：同一时刻只允许一个下载，避免多线程抢同一个 .part）
MODEL_DL: Dict[str, Any] = {
    "running": False, "done": False, "error": "", "current": "",
    "done_bytes": 0, "total_bytes": 0, "index": 0, "count": 0,
    "log": [], "ids": [],
}
MODEL_DL_LOCK = threading.Lock()


def _model_state(mid: str) -> Dict[str, Any]:
    """单个模型是否已就绪 + 已占字节。"""
    try:
        if mid.startswith("v3_"):
            import manga_v3
            return manga_v3.model_state(
                mid[3:], os.environ.get("MANGA_V3_MODEL_DIR") or "")
        if mid == "nllb":
            import manga18_local_translate as lt
            files = [(lt.MODEL_DIR / rel) for rel in lt.FILES]
            got = sum(f.stat().st_size for f in files if f.is_file())
            return {"ready": lt.models_ready(), "bytes": got}
        import manga18_ocr as mo
        cat = next((m for m in MODEL_CATALOG if m["id"] == mid), None)
        if not cat:
            return {"ready": False, "bytes": 0}
        p = mo.MODEL_DIR / Path(mo.REC_MODELS[cat["lang"]][0]).name
        return {"ready": p.is_file() and p.stat().st_size > 0,
                "bytes": p.stat().st_size if p.is_file() else 0}
    except Exception:  # noqa: BLE001
        return {"ready": False, "bytes": 0}


@app.get("/api/models")
def api_models():
    """模型清单：中文名、说明、大小、是否已下载。"""
    items = []
    for m in MODEL_CATALOG:
        st = _model_state(m["id"])
        items.append({**m, "ready": st["ready"], "bytes": st["bytes"]})
    with MODEL_DL_LOCK:
        dl = {k: (list(v) if isinstance(v, list) else v) for k, v in MODEL_DL.items()}
    return {"items": items, "download": dl,
            "engine": DEFAULT_ENGINE,
            "model_dir": str(_model_dir_hint())}


def _model_dir_hint() -> Path:
    try:
        import manga18_local_translate as lt
        return lt.MODEL_DIR.parent
    except Exception:  # noqa: BLE001
        return HERE / "models"


def _model_worker(ids: List[str]) -> None:
    """后台顺序下载选中的模型。"""
    import manga18_local_translate as lt
    import manga18_ocr as mo

    def log(msg: str) -> None:
        with MODEL_DL_LOCK:
            MODEL_DL["log"].append(msg)
            MODEL_DL["log"] = MODEL_DL["log"][-200:]

    try:
        for i, mid in enumerate(ids, 1):
            with MODEL_DL_LOCK:
                MODEL_DL.update(current=mid, index=i, count=len(ids),
                                done_bytes=0, total_bytes=0)
            cat = next((m for m in MODEL_CATALOG if m["id"] == mid), None)
            if not cat:
                continue
            log(f"[{i}/{len(ids)}] {cat['name']}")

            def prog(done: int, total: int, index: int = 0, count: int = 0,
                     rel: str = "", _mid=mid) -> None:
                # on_progress 由 ensure_models 以 5 个位置参数调用：
                #   (done_bytes, total_bytes, index, count, rel)
                # 这里全部收下，只取前两个更新进度，其余忽略。
                with MODEL_DL_LOCK:
                    MODEL_DL["done_bytes"] = done
                    MODEL_DL["total_bytes"] = total

            if mid == "nllb":
                ok = lt.ensure_models(log=log, on_progress=prog)
                if not ok:
                    raise RuntimeError("离线翻译模型下载失败（详见日志）")
            elif mid.startswith("v3_"):
                import manga_v3
                ok = manga_v3.ensure_model(
                    mid[3:], os.environ.get("MANGA_V3_MODEL_DIR") or "",
                    log=log, on_bytes=prog)
                if not ok:
                    raise RuntimeError(f"{cat['name']} 下载失败（详见日志）")
                log(f"  · {cat['name']} 就绪")
            else:
                mo.ensure_rec_model(cat["lang"], on_bytes=prog)
                log(f"  · {cat['name']} 就绪")
        with MODEL_DL_LOCK:
            MODEL_DL.update(running=False, done=True, current="")
        log("全部完成")
    except Exception as e:  # noqa: BLE001
        with MODEL_DL_LOCK:
            MODEL_DL.update(running=False, done=True, error=f"{type(e).__name__}: {e}")
        log(f"× 失败：{e}")
    finally:
        with MODEL_DL_LOCK:
            MODEL_DL["running"] = False


@app.post("/api/models/download")
async def api_models_download(payload: dict):
    """启动模型下载。payload: {"ids": ["nllb", ...]} 或 {"all": true}。"""
    with MODEL_DL_LOCK:
        if MODEL_DL["running"]:
            raise HTTPException(409, "已有下载任务在进行，请等它结束")
        if payload.get("all"):
            ids = [m["id"] for m in MODEL_CATALOG if not _model_state(m["id"])["ready"]]
        else:
            ids = [str(x) for x in (payload.get("ids") or [])]
        if not ids:
            raise HTTPException(400, "没有需要下载的模型（可能都已就绪）")
        MODEL_DL.update(running=True, done=False, error="", current="",
                        done_bytes=0, total_bytes=0, index=0, count=len(ids),
                        log=[], ids=list(ids))
    threading.Thread(target=_model_worker, args=(ids,), daemon=True,
                     name="model-dl").start()
    return {"ok": True, "ids": ids}


@app.get("/api/models/progress")
def api_models_progress():
    with MODEL_DL_LOCK:
        dl = {k: (list(v) if isinstance(v, list) else v) for k, v in MODEL_DL.items()}
    return {"download": dl}


def main() -> int:
    import argparse
    import uvicorn

    ap = argparse.ArgumentParser(description="manga-club-translate 网页控制台")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=7860)
    ap.add_argument("--reload", action="store_true")
    a = ap.parse_args()
    print(f"产物目录：{OUT_DIR}")
    print(f"OCR 服务：{OCR_URL}")
    print(f"打开：http://{a.host}:{a.port}")
    uvicorn.run(app, host=a.host, port=a.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
