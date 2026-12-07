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


def download(repo_id: str, local_dir: Path, allow_patterns=None):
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


def install_translation_models():
    download("Helsinki-NLP/opus-mt-en-zh", MODELS / "opus-mt-en-zh")
    download("facebook/nllb-200-distilled-600M", MODELS / "nllb-200-distilled-600M")


def install_vlm():
    download("jzhang533/PaddleOCR-VL-For-Manga", MODELS / "vl_manga")


def main():
    parser = argparse.ArgumentParser(description="下载漫画 OCR 翻译服务所需模型")
    parser.add_argument("--with-vlm", action="store_true", help="同时下载极致精度 VLM 模型（额外约 1.8GB）")
    parser.add_argument("--ocr-only", action="store_true", help="只下载 OCR 模型，不下载翻译模型")
    args = parser.parse_args()

    if not (MODELS / "v5_server" / "rec.onnx").exists() or not (MODELS / "v5_korean" / "rec.onnx").exists():
        install_ocr_models()
    else:
        print("OCR 模型已存在，跳过。")

    if not args.ocr_only:
        if not (MODELS / "opus-mt-en-zh").exists():
            install_translation_models()
        else:
            print("翻译模型目录已存在，跳过（如需重下请删除对应目录）。")

    if args.with_vlm and not (MODELS / "vl_manga" / "model.safetensors").exists():
        install_vlm()

    print("\n全部模型准备完成。")
    print("下一步：pip install -r requirements.txt && python app.py")


if __name__ == "__main__":
    main()
