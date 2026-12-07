"""只跑 GUI 那一层 —— 改界面/布局时迭代用，省得每改一行都跑整套十层。

和 run_suite_fresh.py 一样用**时间戳目录**（本来不存在 → 不会触发删除护栏），
配置也重定向到临时文件，不碰用户真实的 manga18_config.json。

用法：
    python debug/run_gui_layer.py
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import manga18_dl as core  # noqa: E402
import test_all as TA  # noqa: E402


def main() -> int:
    tag = time.strftime("%H%M%S")
    out = ROOT / f"_t_gui_{tag}"
    srv = TA.start_site()
    url = f"{core.BASE}/manhwa/demo"
    saved_cfg_path = core.default_config_path
    core.default_config_path = lambda: out / "_test_config.json"
    try:
        ok = TA.test_gui(url, out)
    finally:
        core.default_config_path = saved_cfg_path
        TA._stop_server(srv)
    print("\nGUI 层：", "通过" if ok else "失败", "（产物", out.name, "）")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
