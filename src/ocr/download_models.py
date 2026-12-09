#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""下载项目所需模型到 ./models。

用法：
    python download_models.py              # OCR + 英/日/韩翻译模型（约 2.8GB）
    python download_models.py --with-vlm   # 额外下载极致精度 VLM（再 +1.8GB）

依赖：pip install huggingface_hub
所有下载均带断点续传与重试；已存在的文件会跳过。
"""
import argparse
import os
import shutil
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
MODELS = BASE / "models"


def verify_model_file(path: Path) -> bool:
    """校验 PyTorch 旧格式 .bin 的 zip CRC——断流下载经常「大小对、内容坏」。"""
    if not path.is_file() or path.stat().st_size == 0:
        return False
    if path.suffix != ".bin":
        return True
    try:
        import zipfile
        with zipfile.ZipFile(path) as z:
            return z.testzip() is None
    except Exception:
        return False


def download(repo_id: str, local_dir: Path, allow_patterns=None, force_download=False):
    try:
        from huggingface_hub import snapshot_download
    except ImportError:
        raise SystemExit("缺少依赖，请先执行：pip install huggingface_hub")

    local_dir.mkdir(parents=True, exist_ok=True)
    print(f"\n>>> 下载 {repo_id} -> {local_dir}", flush=True)
    snapshot_download(
        repo_id=repo_id,
        local_dir=str(local_dir),
        allow_patterns=allow_patterns,
        max_workers=2,
        force_download=force_download,
    )
    print(f"    完成：{repo_id}", flush=True)


def install_ocr_models():
    """PP-OCRv5 ONNX 识别模型（中英日统一 + 韩文专用）。"""
    cache = MODELS / ".hf_ocr_cache"
    patterns = ["languages/chinese/*", "languages/korean/*"]
    download("monkt/paddleocr-onnx", cache, allow_patterns=patterns)

    mapping = [
        (cache / "languages" / "chinese" / "rec.onnx", MODELS / "v5_server" / "rec.onnx"),
        (cache / "languages" / "chinese" / "dict.txt", MODELS / "v5_server" / "dict.txt"),
        (cache / "languages" / "korean" / "rec.onnx", MODELS / "v5_korean" / "rec.onnx"),
        (cache / "languages" / "korean" / "dict.txt", MODELS / "v5_korean" / "dict.txt"),
    ]
    for src, dst in mapping:
        if not src.exists():
            raise SystemExit(
                f"模型文件缺失：{src}\n"
                "HF 仓库结构可能已变化，请参照 README「模型准备」手动下载并重命名。"
            )
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        print(f"    安装：{dst.relative_to(BASE)}", flush=True)

    # 缓存只用于中转，不纳入仓库
    shutil.rmtree(cache, ignore_errors=True)


def install_translation_models(force_nllb: bool = False):
    download("Helsinki-NLP/opus-mt-en-zh", MODELS / "opus-mt-en-zh")
    if force_nllb:
        # huggingface_hub 的断点续传会保留坏字节；大小对了也不代表能加载。
        # 强制重下时先删掉本地权重，让它从 0 开始拿。
        bad = MODELS / "nllb-200-distilled-600M" / "pytorch_model.bin"
        if bad.exists():
            print(f"    删除待重下：{bad}")
            bad.unlink()
        download("facebook/nllb-200-distilled-600M",
                 MODELS / "nllb-200-distilled-600M", force_download=True)
    else:
        download("facebook/nllb-200-distilled-600M", MODELS / "nllb-200-distilled-600M")


def install_vlm():
    """下载漫画 VLM 权重，并搭好配套的 transformers 4.57 隔离环境。

    模型自带自定义代码（auto_map）要求 transformers 4.57.x，和主环境的 5.x
    不兼容；用 --system-site-packages 复用已有的 torch，只在 venv 里覆盖
    transformers 与 huggingface-hub。用官方源 + --no-deps，避免依赖解析卡死。
    """
    download("jzhang533/PaddleOCR-VL-For-Manga", MODELS / "vl_manga")

    import subprocess
    import sys
    venv = BASE / ".vlvenv"
    vpy = venv / "bin" / "python"
    if sys.platform == "win32":
        vpy = venv / "Scripts" / "python.exe"
    if not vpy.is_file():
        print(f"\n>>> 建 VLM 专用环境 {venv}")
        subprocess.run([sys.executable, "-m", "venv", "--system-site-packages",
                        str(venv)], check=True)
    ok = False
    try:
        out = subprocess.run(
            [str(vpy), "-c", "import transformers;print(transformers.__version__)"],
            capture_output=True, text=True)
        ok = out.returncode == 0 and out.stdout.strip().startswith("4.")
    except Exception:  # noqa: BLE001
        pass
    if not ok:
        print(">>> 安装 transformers==4.57.1 + huggingface-hub==0.36.0（官方源）")
        subprocess.run([str(vpy), "-m", "pip", "install", "--no-deps",
                        "-i", "https://pypi.org/simple",
                        "transformers==4.57.1", "huggingface-hub==0.36.0"], check=True)
    print("VLM 专用环境就绪。")


def main():
    parser = argparse.ArgumentParser(description="下载漫画 OCR 翻译服务所需模型")
    parser.add_argument("--with-vlm", action="store_true", help="同时下载极致精度 VLM 模型（额外约 1.8GB）")
    parser.add_argument("--ocr-only", action="store_true", help="只下载 OCR 模型，不下载翻译模型")
    parser.add_argument("--force-nllb", action="store_true",
                        help="强制重新下载 NLLB 权重（译文为空/乱码时用它修）")
    parser.add_argument("--verify", action="store_true", help="只校验已下载模型，不下载")
    args = parser.parse_args()

    if args.verify:
        nllb_bin = MODELS / "nllb-200-distilled-600M" / "pytorch_model.bin"
        ok = verify_model_file(nllb_bin)
        print(f"NLLB 权重校验：{'通过' if ok else '损坏 —— 请跑 --force-nllb'}")
        if not ok:
            raise SystemExit(1)
        return

    if not (MODELS / "v5_server" / "rec.onnx").exists() or not (MODELS / "v5_korean" / "rec.onnx").exists():
        install_ocr_models()
    else:
        print("OCR 模型已存在，跳过。")

    if not args.ocr_only:
        nllb_bin = MODELS / "nllb-200-distilled-600M" / "pytorch_model.bin"
        if args.force_nllb or not (MODELS / "opus-mt-en-zh").exists() or not verify_model_file(nllb_bin):
            if nllb_bin.exists() and not verify_model_file(nllb_bin) and not args.force_nllb:
                print("NLLB 权重校验失败（下载可能中断），自动重下……")
                args.force_nllb = True
            install_translation_models(force_nllb=args.force_nllb)
        else:
            print("翻译模型目录已存在且校验通过，跳过。")

    if args.with_vlm and not (MODELS / "vl_manga" / "model.safetensors").exists():
        install_vlm()

    print("\n全部模型准备完成。")
    print("下一步：pip install -r requirements.txt && python app.py")


if __name__ == "__main__":
    main()
