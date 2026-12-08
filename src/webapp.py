#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""网页版控制台：浏览器里选漫画 → 勾话 → 一键汉化 → 直接下载成品。

和 tkinter 那两套界面（`manga18_gui.py` / `unified_gui.py`）的区别只有一个：
**跑在服务器上，用浏览器操作**。所以同一份 `manga_pipeline.py` 被复用，
这里只做三件事：把选漫画/选话变成接口、把长任务丢到后台线程、把产物挂成下载链接。

启动：

    python webapp.py                       # http://127.0.0.1:8080
    python webapp.py --port 9000 --host 0.0.0.0

环境变量：

    MANGA_OUT      产物根目录（默认 ./outputs）
    MANGA_OCR_URL  本地 OCR 服务地址（默认 http://127.0.0.1:8000）

安全说明：默认只监听 127.0.0.1。要对外开就自己加认证反代 —— 这个服务没有鉴权，
谁连上谁就能让服务器去下载和跑 OCR。
"""

from __future__ import annotations

import io
import json
import os
import queue
import re
import secrets
import shutil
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
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response

import manga18_dl as core
import manga18_translate as tr
import manga_pipeline as pipe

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
    否则一重启就只剩一堆没有出处的文件。日志不存（太长，也没必要）。"""
    with JOBS_LOCK:
        data = [{"id": j.id, "url": j.url, "title": j.title,
                 "chapters": j.chapters, "opts": j.opts, "status": j.status,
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
        dl_jobs=int(o.get("dl_jobs") or 4),
        tr_jobs=int(o.get("tr_jobs") or 3),
        proxy=o.get("proxy") or "",
        cookie=o.get("cookie") or "",
        pack_cbz=bool(o.get("pack_cbz", True)),
        merge=bool(o.get("merge", True)),
        keep_images=bool(o.get("keep_images", True)),
        overwrite=bool(o.get("overwrite")),
        no_sfx=bool(o.get("no_sfx")),
        pages=o.get("pages") or "",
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
            c = core.Client(cookie=cookie, proxy=proxy, timeout=12)
            html = c.get_text(core.BASE + "/")
            site.update(ok=True, detail=f"{len(html)} 字节")
        except core.SiteError as e:
            site["detail"] = str(e).splitlines()[0]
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
            "jobs": len(JOBS)}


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


@app.get("/api/chapters")
def api_chapters(url: str, cookie: str = "", proxy: str = ""):
    try:
        info = _pipeline(cookie, proxy).chapters(url)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"章节拉取失败：{e}")
    return {"title": info.title, "url": info.url,
            "cover": getattr(info, "cover", "") or "",
            "total": len(info.chapters),
            "declared": getattr(info, "declared_chapters", 0) or 0,
            "chapters": [{"number": c.number, "label": c.label, "url": c.url}
                         for c in info.chapters]}


@app.post("/api/jobs")
async def api_create_job(payload: dict):
    url = (payload.get("url") or "").strip()
    chapters = payload.get("chapters") or []
    if not url:
        raise HTTPException(400, "缺少漫画地址")
    if not chapters:
        raise HTTPException(400, "一话都没选")
    nums = sorted({float(n) for n in chapters})
    job = Job(id=uuid.uuid4().hex[:10], url=url,
              title=(payload.get("title") or url).strip(),
              chapters=nums, opts=payload.get("opts") or {})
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
    # 安全：只代理本站图片，绝不当开放代理用
    if not url.startswith(core.BASE):
        raise HTTPException(400, "只允许代理本站图片")
    now = time.time()
    hit = _COVER_CACHE.get(url)
    if hit and now - hit[0] < 3600:
        data, ctype = hit[1], hit[2]
    else:
        try:
            c = core.Client(cookie=cookie, proxy=proxy, timeout=12)
            data = c.get_bytes(url, referer=core.BASE + "/")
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


def main() -> int:
    import argparse
    import uvicorn

    ap = argparse.ArgumentParser(description="manga-club-translate 网页控制台")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--reload", action="store_true")
    a = ap.parse_args()
    print(f"产物目录：{OUT_DIR}")
    print(f"OCR 服务：{OCR_URL}")
    print(f"打开：http://{a.host}:{a.port}")
    uvicorn.run(app, host=a.host, port=a.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
