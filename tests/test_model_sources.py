"""模型下载源选择模块测试。

覆盖：源归一化 / 各源 URL 构造 / 首选源排序 / 原生源排序 / 自定义镜像 / 去重。
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"


class _Probe:
    """在子进程里导入模块，避免环境变量污染。"""

    def __init__(self, env=None):
        self.env = os.environ.copy()
        self.env["PYTHONPATH"] = str(SRC)
        for k in ("MANGA_MODEL_SOURCE", "MANGA_MODEL_HF_MIRROR", "HF_ENDPOINT"):
            self.env.pop(k, None)
        self.env.update(env or {})

    def run(self, code):
        r = subprocess.run([sys.executable, "-c", code], env=self.env,
                           capture_output=True, text=True, cwd=str(SRC))
        assert r.returncode == 0, r.stderr
        return r.stdout.strip()


def test_normalize_source():
    code = r"""
import model_sources as ms
import json
print(json.dumps({
    "hf": ms.normalize_source("hf"),
    "hf_alias": ms.normalize_source("HuggingFace"),
    "intl": ms.normalize_source("魔塔国际"),
    "intl_alias": ms.normalize_source("modelscope.ai"),
    "cn": ms.normalize_source("魔塔国内"),
    "cn_alias": ms.normalize_source("modelscope.cn"),
    "auto": ms.normalize_source(""),
    "unknown": ms.normalize_source("foobar"),
}))
"""
    import json
    d = json.loads(_Probe().run(code))
    assert d == {
        "hf": "hf", "hf_alias": "hf",
        "intl": "modelscope_intl", "intl_alias": "modelscope_intl",
        "cn": "modelscope_cn", "cn_alias": "modelscope_cn",
        "auto": "auto", "unknown": "auto",
    }, d


def test_urls_for_each_source():
    code = r"""
import model_sources as ms
import json
print(json.dumps({
    "hf": ms.urls_for("hf", "owner/repo", "main", "a.onnx"),
    "intl": ms.urls_for("modelscope_intl", "owner/repo", "main", "a.onnx"),
    "cn": ms.urls_for("modelscope_cn", "owner/repo", "main", "a.onnx"),
}))
"""
    import json
    d = json.loads(_Probe().run(code))
    assert d["hf"][0] == "https://huggingface.co/owner/repo/resolve/main/a.onnx"
    assert any("hf-mirror.com" in u for u in d["hf"])
    assert d["intl"] == ["https://www.modelscope.ai/models/owner/repo/resolve/main/a.onnx"]
    assert d["cn"] == [
        "https://www.modelscope.cn/models/owner/repo/resolve/main/a.onnx",
        "https://modelscope.cn/models/owner/repo/resolve/main/a.onnx",
    ]


def test_auto_uses_native_source_first():
    """auto 模式：原生源排最前。"""
    code = r"""
import model_sources as ms
import json
cn_first = ms.candidates("o/r", "main", "f", native="modelscope_cn")
hf_first = ms.candidates("o/r", "main", "f", native="hf")
print(json.dumps({"cn": cn_first[0], "hf": hf_first[0]}))
"""
    import json
    d = json.loads(_Probe({"MANGA_MODEL_SOURCE": ""}).run(code))
    assert "modelscope.cn" in d["cn"], d
    assert "huggingface.co" in d["hf"], d


def test_preferred_source_overrides_native():
    """显式选源时，该源排最前（即使不是原生源）。"""
    code = r"""
import model_sources as ms
import json
print(json.dumps(ms.candidates("o/r", "main", "f", native="modelscope_cn")))
"""
    import json
    # 选 HF：HF 应排第一
    d = json.loads(_Probe({"MANGA_MODEL_SOURCE": "hf"}).run(code))
    assert "huggingface.co" in d[0], d
    # 选魔塔国际：.ai 应排第一
    d = json.loads(_Probe({"MANGA_MODEL_SOURCE": "魔塔国际"}).run(code))
    assert "modelscope.ai" in d[0], d
    # 选魔塔国内：.cn 应排第一
    d = json.loads(_Probe({"MANGA_MODEL_SOURCE": "modelscope_cn"}).run(code))
    assert "modelscope.cn" in d[0], d


def test_all_sources_present_as_fallback():
    """无论选哪个源，三个源的 URL 都应作为回退保留（去重后）。"""
    code = r"""
import model_sources as ms
import json
u = ms.candidates("o/r", "main", "f", native="hf")
print(json.dumps(u))
"""
    import json
    d = json.loads(_Probe({"MANGA_MODEL_SOURCE": "modelscope_cn"}).run(code))
    joined = " ".join(d)
    assert "modelscope.cn" in joined, d
    assert "modelscope.ai" in joined, d
    assert "huggingface.co" in joined, d
    assert len(d) == len(set(d)), "URL 应去重"


def test_custom_mirror_appended():
    """自定义镜像前缀追加到末尾。"""
    code = r"""
import model_sources as ms
import json
u = ms.candidates("o/r", "main", "f", native="hf", custom_mirror="https://my.mirror")
print(json.dumps(u))
"""
    import json
    d = json.loads(_Probe().run(code))
    assert d[-1] == "https://my.mirror/o/r/resolve/main/f", d


def test_hf_endpoint_as_mirror():
    """HF_ENDPOINT 作为 HF 镜像来源。"""
    code = r"""
import model_sources as ms
import json
print(json.dumps(ms.urls_for("hf", "o/r", "main", "f")))
"""
    import json
    d = json.loads(_Probe({"HF_ENDPOINT": "https://mirror.example.com"}).run(code))
    assert "https://mirror.example.com/o/r/resolve/main/f" in d, d


def test_all_three_modules_use_shared_source():
    """回归保护：三个下载模块都应通过 model_sources 生成候选。"""
    for f in ("manga18_ocr.py", "manga18_local_translate.py", "manga_v3.py"):
        code = (SRC / f).read_text(encoding="utf-8")
        assert "model_sources" in code and "ms.candidates" in code, \
            f"{f} 未接入统一源选择"
