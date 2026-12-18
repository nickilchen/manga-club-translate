"""模型下载源选择（HF / 魔塔国际 / 魔塔国内）。

三个下载模块（manga18_ocr 识别 / manga18_local_translate 翻译 / manga_v3 流水线）
统一通过本模块生成候选 URL，实现「选一个源优先下载，失败自动回退其余源」。

源 ID
----
  hf              HuggingFace（huggingface.co，自动追加 hf-mirror 镜像）
  modelscope_intl 魔塔国际站（www.modelscope.ai）
  modelscope_cn   魔塔国内站（www.modelscope.cn，自动追加裸域名 modelscope.cn）
  auto            智能：用模型自己的原生源排最前（默认）

说明：魔塔国际(.ai) 与国内(.cn) 是两套独立仓库集合——iic 官方模型两边都有，
但大量社区镜像（Xenova/RapidAI/ogkalu 等）只在国内站。所以「魔塔国际」源对
这些模型会 404；下载器会把 404 当成一次失败继续尝试下一个源，不影响最终成功。
用户显式选某源 = 该源优先；auto = 每个模型用其原生源优先。

配置
----
  MANGA_MODEL_SOURCE  首选源，取上面的 ID，默认 auto。也可在网页「模型下载」里选。
  各模块原有的 MANGA_*_MIRROR 自定义镜像仍作为额外候选保留。

URL 规范坐标：repo = "owner/name"，rev = 分支/tag，path = 仓库内相对路径。
"""
from __future__ import annotations

import os
from typing import List, Optional

# 源 ID 常量
HF = "hf"
MS_INTL = "modelscope_intl"
MS_CN = "modelscope_cn"
AUTO = "auto"

SOURCES = (AUTO, HF, MS_INTL, MS_CN)

SOURCE_LABELS = {
    AUTO: "智能（推荐）",
    HF: "HuggingFace",
    MS_INTL: "魔塔国际",
    MS_CN: "魔塔国内",
}

# 魔塔国内站两个域名互为备份（同一服务）
_MS_CN_HOSTS = ("www.modelscope.cn", "modelscope.cn")


def normalize_source(value: str) -> str:
    """把各种写法归一到源 ID，未知值回落到 auto。"""
    v = (value or "").strip().lower().replace("-", "_")
    aliases = {
        "": AUTO, "auto": AUTO, "default": AUTO, "智能": AUTO, "自动": AUTO,
        "hf": HF, "huggingface": HF, "huggingface.co": HF, "hugging face": HF,
        "modelscope_intl": MS_INTL, "modelscope_int": MS_INTL,
        "modelscope.ai": MS_INTL, "intl": MS_INTL, "国际": MS_INTL,
        "魔塔国际": MS_INTL, "魔塔国际站": MS_INTL, "modelscope 国际": MS_INTL,
        "modelscope_cn": MS_CN, "modelscope": MS_CN, "modelscope.cn": MS_CN,
        "cn": MS_CN, "国内": MS_CN, "魔塔": MS_CN, "魔塔国内": MS_CN,
        "魔塔国内站": MS_CN, "modelscope 国内": MS_CN,
    }
    return aliases.get(v, AUTO)


def get_preferred_source() -> str:
    """读取当前首选源（归一化）。"""
    return normalize_source(os.environ.get("MANGA_MODEL_SOURCE", AUTO))


# ---- 各源的 URL 构造 ------------------------------------------------------

def _hf_urls(repo: str, rev: str, path: str) -> List[str]:
    tail = f"{repo}/resolve/{rev}/{path}"
    urls = [f"https://huggingface.co/{tail}"]
    # hf-mirror：优先用显式镜像变量，其次 HF_ENDPOINT，最后默认 hf-mirror.com
    mirror = (os.environ.get("MANGA_MODEL_HF_MIRROR", "").strip().rstrip("/")
              or os.environ.get("HF_ENDPOINT", "").strip().rstrip("/")
              or "https://hf-mirror.com")
    if "huggingface.co" not in mirror:
        urls.append(f"{mirror}/{tail}")
    return urls


def _ms_cn_urls(repo: str, rev: str, path: str) -> List[str]:
    return [f"https://{h}/models/{repo}/resolve/{rev}/{path}" for h in _MS_CN_HOSTS]


def _ms_intl_urls(repo: str, rev: str, path: str) -> List[str]:
    return [f"https://www.modelscope.ai/models/{repo}/resolve/{rev}/{path}"]


def urls_for(source: str, repo: str, rev: str, path: str) -> List[str]:
    """单个源的候选 URL 列表。"""
    source = normalize_source(source)
    if source == HF:
        return _hf_urls(repo, rev, path)
    if source == MS_INTL:
        return _ms_intl_urls(repo, rev, path)
    if source == MS_CN:
        return _ms_cn_urls(repo, rev, path)
    return []  # auto 由 candidates 展开为各源


def candidates(repo: str, rev: str, path: str,
               native: str = MS_CN,
               preferred: Optional[str] = None,
               custom_mirror: str = "") -> List[str]:
    """按「首选源 → 原生源 → 其余源」顺序生成去重后的候选 URL。

    repo: "owner/name"；rev: 分支/tag；path: 仓库内相对路径。
    native: 该模型原生所在源（auto 模式下它排最前）。
    preferred: 显式首选源；None 时读 MANGA_MODEL_SOURCE。
    custom_mirror: 模块自带的自定义镜像前缀（拼成 <mirror>/<repo>/resolve/<rev>/<path>）。
    """
    pref = normalize_source(preferred) if preferred is not None else get_preferred_source()
    nat = normalize_source(native)

    # 确定源顺序：用户显式选源时它第一；否则原生源第一。
    if pref == AUTO:
        first = nat
    else:
        first = pref

    order = [first]
    for s in (HF, MS_INTL, MS_CN):
        if s not in order:
            order.append(s)

    out: List[str] = []
    seen: set = set()
    for s in order:
        for u in urls_for(s, repo, rev, path):
            if u not in seen:
                seen.add(u)
                out.append(u)

    # 自定义镜像追加到末尾（作为补充回退，不打乱主源顺序）
    mirror = (custom_mirror or "").strip().rstrip("/")
    if mirror:
        extra = f"{mirror}/{repo}/resolve/{rev}/{path}"
        if extra not in seen:
            out.append(extra)
    return out


def source_info() -> dict:
    """给 API / 设置页展示的当前源配置。"""
    pref = get_preferred_source()
    return {
        "current": pref,
        "current_label": SOURCE_LABELS.get(pref, pref),
        "options": [{"id": s, "label": SOURCE_LABELS[s]} for s in SOURCES],
    }
