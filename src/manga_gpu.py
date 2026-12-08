#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GPU 探测：这台机器能不能加速、能加速到哪一步。

项目里有三条推理链，能不能上 GPU 是三件**互不相干**的事，所以不能只问一句
「有显卡吗」：

    链路              后端            上 GPU 的条件
    ----------------  --------------  ------------------------------------------
    OCR（RapidOCR）   onnxruntime     装了 onnxruntime-gpu + CUDA/cuDNN 匹配
    NLLB 离线翻译     onnxruntime     同上（同一个 EP，只是另一个模型）
    本地大模型        vLLM/Ollama     那是**另一个进程**的事，这里只管探测和提示

也就是说：机器上插着 4090，但 `pip install onnxruntime`（CPU 版）时，
OCR 一样跑在 CPU 上 —— 这种「有卡没用上」是最常见的坑。所以这里分别记录
`present`（物理上有卡）、`ort_cuda`（onnxruntime 能不能用）、`torch_cuda`
（torch 能不能用），并在 `hint()` 里直接给出该装什么。

开关（环境变量）：

    MANGA_DEVICE=auto|cuda|cpu    默认 auto；cpu = 强制不用 GPU（排障用）
    MANGA_GPU_ID=0                多卡时选哪张

探测本身**不 import torch**（一次 2 秒，健康检查会被拖慢），优先问
`nvidia-smi` 和 `onnxruntime.get_available_providers()`，两个都是毫秒级。
真需要 torch 的显存信息时才 `deep=True`。
"""

from __future__ import annotations

import functools
import os
import platform
import shutil
import subprocess
import threading
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

__all__ = [
    "GPUInfo", "detect", "use_gpu", "onnx_providers", "torch_device",
    "describe", "report", "hint", "reset_cache",
]

_CACHE: Optional["GPUInfo"] = None
_LOCK = threading.Lock()


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------
def _env_device() -> str:
    return (os.environ.get("MANGA_DEVICE") or "auto").strip().lower()


def _env_gpu_id() -> int:
    try:
        return max(0, int(os.environ.get("MANGA_GPU_ID") or 0))
    except ValueError:
        return 0


def _nvidia_smi() -> Optional[Dict[str, str]]:
    """问驱动要一张卡的型号/显存/驱动版本。没有 nvidia-smi 就返回 None。"""
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None
    try:
        out = subprocess.run(
            [exe, "--query-gpu=index,name,memory.total,memory.used,driver_version",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0 or not out.stdout.strip():
        return None
    gid = _env_gpu_id()
    rows = [r for r in out.stdout.strip().splitlines() if r.strip()]
    pick = rows[0]
    for r in rows:                       # 多卡时按 MANGA_GPU_ID 挑
        parts = [p.strip() for p in r.split(",")]
        if parts and parts[0].isdigit() and int(parts[0]) == gid:
            pick = r
            break
    parts = [p.strip() for p in pick.split(",")]
    if len(parts) < 5:
        return None
    return {"index": parts[0], "name": parts[1], "total": parts[2],
            "used": parts[3], "driver": parts[4]}


def _ort_providers() -> List[str]:
    try:
        import onnxruntime as ort
        return list(ort.get_available_providers())
    except Exception:  # noqa: BLE001
        return []


@functools.lru_cache(maxsize=1)
def _ort_version() -> str:
    try:
        import onnxruntime as ort
        return str(ort.__version__)
    except Exception:  # noqa: BLE001
        return ""


def _torch_probe() -> Dict[str, object]:
    """只有 deep 探测才会走这里。torch 没装也不报错。"""
    try:
        import torch
    except Exception:  # noqa: BLE001
        return {"ok": False}
    try:
        cuda = bool(torch.cuda.is_available())
        mps = bool(getattr(getattr(torch, "backends", None), "mps", None)
                   and torch.backends.mps.is_available())
        info: Dict[str, object] = {"ok": True, "cuda": cuda, "mps": mps,
                                   "version": str(torch.__version__)}
        if cuda:
            idx = _env_gpu_id()
            info["name"] = torch.cuda.get_device_name(idx)
            props = torch.cuda.get_device_properties(idx)
            info["vram_total_mb"] = int(props.total_memory / (1 << 20))
        return info
    except Exception:  # noqa: BLE001
        return {"ok": False}


# --------------------------------------------------------------------------
# 探测结果
# --------------------------------------------------------------------------
@dataclass
class GPUInfo:
    present: bool = False           # 物理上有可用加速器
    backend: str = "cpu"            # cuda | mps | cpu
    name: str = ""
    vram_total_mb: int = 0
    vram_used_mb: int = 0
    driver: str = ""
    ort_providers: List[str] = field(default_factory=list)
    ort_cuda: bool = False
    ort_version: str = ""
    torch_cuda: bool = False
    torch_mps: bool = False
    torch_version: str = ""
    forced_cpu: bool = False        # 用户用 MANGA_DEVICE=cpu 关掉了
    reason: str = ""                # 判定依据，排障时看这一行

    # -- 派生 ------------------------------------------------------------
    @property
    def active(self) -> bool:
        """最终会不会真的用 GPU。"""
        if self.forced_cpu or not self.present:
            return False
        if self.backend == "cuda":
            return self.ort_cuda or self.torch_cuda
        return self.backend == "mps" and self.torch_mps

    @property
    def vram_free_mb(self) -> int:
        return max(0, self.vram_total_mb - self.vram_used_mb)

    @property
    def label(self) -> str:
        if not self.present:
            return "CPU"
        return {"cuda": "GPU", "mps": "GPU(MPS)"}.get(self.backend, "CPU")

    def as_dict(self) -> Dict[str, object]:
        return {
            "present": self.present, "backend": self.backend, "active": self.active,
            "name": self.name, "label": self.label,
            "vram_total_mb": self.vram_total_mb,
            "vram_used_mb": self.vram_used_mb,
            "vram_free_mb": self.vram_free_mb,
            "driver": self.driver,
            "ort_cuda": self.ort_cuda, "ort_providers": self.ort_providers,
            "ort_version": self.ort_version,
            "torch_cuda": self.torch_cuda, "torch_mps": self.torch_mps,
            "torch_version": self.torch_version,
            "forced_cpu": self.forced_cpu, "reason": self.reason,
            "summary": describe(), "hint": hint(),
        }


def _build(deep: bool = False) -> GPUInfo:
    info = GPUInfo(ort_providers=_ort_providers(),
                   ort_version=_ort_version(),
                   ort_cuda="CUDAExecutionProvider" in _ort_providers())
    dev = _env_device()
    info.forced_cpu = dev == "cpu"

    smi = _nvidia_smi()
    if smi:
        info.present = True
        info.backend = "cuda"
        info.name = smi["name"]
        info.driver = smi["driver"]
        try:
            info.vram_total_mb = int(float(smi["total"]))
            info.vram_used_mb = int(float(smi["used"]))
        except (TypeError, ValueError):
            pass
        info.reason = "nvidia-smi 报告有 NVIDIA 显卡"
    elif platform.system() == "Darwin" and platform.machine() == "arm64":
        info.present = True
        info.backend = "mps"
        info.name = "Apple Silicon"
        info.reason = "Apple Silicon（MPS）"

    if deep or (info.present and not info.ort_cuda):
        t = _torch_probe()
        if t.get("ok"):
            info.torch_version = str(t.get("version") or "")
            info.torch_cuda = bool(t.get("cuda"))
            info.torch_mps = bool(t.get("mps"))
            if info.torch_cuda and not info.present:
                info.present = True
                info.backend = "cuda"
                info.name = str(t.get("name") or info.name)
                info.vram_total_mb = int(t.get("vram_total_mb") or 0)
                info.reason = "torch 报告 CUDA 可用"

    if info.forced_cpu:
        info.reason += "；MANGA_DEVICE=cpu 强制关闭"
    return info


def detect(refresh: bool = False, deep: bool = False) -> GPUInfo:
    """探测本机加速能力（带进程内缓存）。"""
    global _CACHE
    with _LOCK:
        if _CACHE is None or refresh or (deep and not _CACHE.torch_version):
            _CACHE = _build(deep=deep)
        return _CACHE


def reset_cache() -> None:
    """测试用：清掉缓存，下次重新探测。"""
    global _CACHE
    with _LOCK:
        _CACHE = None


def use_gpu() -> bool:
    return detect().active


# --------------------------------------------------------------------------
# 给推理链用
# --------------------------------------------------------------------------
def onnx_providers(gpu_mem_limit_mb: int = 0) -> List[Tuple[str, Dict[str, object]]]:
    """onnxruntime 的 providers 列表。

    只在「真的能用」时才把 CUDA 放进第一位：装了 onnxruntime-gpu 但没有
    CUDA 运行库时，把 CUDA EP 排前面会让会话创建直接抛异常，比慢更糟。
    `gpu_mem_limit_mb` 给 NLLB 这类吃显存的模型限个上限，避免和别的进程抢爆。
    """
    info = detect()
    if not info.active or info.backend != "cuda":
        return ["CPUExecutionProvider"]  # type: ignore[return-value]
    opts: Dict[str, object] = {
        "device_id": _env_gpu_id(),
        "arena_extend_strategy": "kSameAsRequested",
    }
    if gpu_mem_limit_mb > 0:
        opts["gpu_mem_limit"] = int(gpu_mem_limit_mb) * 1024 * 1024
    return [("CUDAExecutionProvider", opts), ("CPUExecutionProvider", {})]  # type: ignore[return-value]


def torch_device() -> str:
    """torch 用哪块设备。没 torch / 没卡就是 cpu。"""
    info = detect()
    if not info.active:
        return "cpu"
    if info.backend == "cuda" and info.torch_cuda:
        return f"cuda:{_env_gpu_id()}"
    if info.backend == "mps" and info.torch_mps:
        return "mps"
    return "cpu"


def cpu_threads(limit: int = 8) -> int:
    """CPU 推理线程数：核多不等于快，超过 8 线程收益很快变负。"""
    return max(1, min(limit, os.cpu_count() or 1))


# --------------------------------------------------------------------------
# 给人看
# --------------------------------------------------------------------------
def describe() -> str:
    i = detect()
    if not i.present:
        return f"CPU · {os.cpu_count() or 1} 核（未检测到 NVIDIA / Apple GPU）"
    vram = f" · {i.vram_total_mb / 1024:.1f} GB" if i.vram_total_mb else ""
    if i.forced_cpu:
        return f"CPU（{i.name} 已被 MANGA_DEVICE=cpu 关闭）"
    if i.backend == "mps":
        return f"GPU(MPS) · {i.name}{vram}"
    if i.active:
        return f"GPU · {i.name}{vram} · onnxruntime CUDA 已启用"
    return f"GPU · {i.name}{vram} · **未启用**（onnxruntime 是 CPU 版）"


def hint() -> str:
    """有卡但没用上时，直接说该装什么。"""
    i = detect()
    if not i.present or i.forced_cpu:
        return ""
    if i.backend == "cuda" and not i.ort_cuda and not i.torch_cuda:
        return ("检测到 NVIDIA 显卡，但当前 onnxruntime 是 CPU 版：\n"
                "  pip uninstall -y onnxruntime && pip install onnxruntime-gpu\n"
                "  （CUDA 版本要和驱动匹配；装完重启服务）")
    if i.backend == "cuda" and i.ort_cuda:
        return ""
    if i.backend == "cuda" and i.torch_cuda and not i.ort_cuda:
        return "onnxruntime 仍是 CPU 版：OCR/翻译走 CPU，只有 torch 模型会用到 GPU。"
    return ""


def report() -> Dict[str, object]:
    return detect().as_dict()


# --------------------------------------------------------------------------
# 自检
# --------------------------------------------------------------------------
def _selftest() -> int:
    checks: List[Tuple[str, bool, object]] = []
    i = detect(deep=False)
    checks.append(("探测不抛异常", isinstance(i, GPUInfo), type(i).__name__))
    checks.append(("backend 合法", i.backend in ("cuda", "mps", "cpu"), i.backend))
    checks.append(("active 是布尔", isinstance(i.active, bool), i.active))
    provs = onnx_providers()
    checks.append(("providers 非空", bool(provs), provs))
    checks.append(("CPU 兜底总在最后",
                   provs[-1] == "CPUExecutionProvider" if isinstance(provs[-1], str)
                   else provs[-1][0] == "CPUExecutionProvider", provs[-1]))
    checks.append(("torch_device 合法", torch_device() in ("cpu", "mps", "cuda:0")
                   or torch_device().startswith("cuda:"), torch_device()))
    checks.append(("summary 非空", bool(describe()), describe()))
    bad = 0
    print("GPU 探测自检\n" + "=" * 56)
    for name, ok, got in checks:
        print(("  √ " if ok else "  × ") + name)
        if not ok:
            bad += 1
            print(f"      实际：{got!r}")
    print("=" * 56)
    print(f"{len(checks) - bad}/{len(checks)} 项通过")
    print(f"当前设备：{describe()}")
    if hint():
        print(hint())
    return 0 if not bad else 1


if __name__ == "__main__":
    raise SystemExit(_selftest())
