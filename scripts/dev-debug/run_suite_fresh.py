"""用全新时间戳目录名跑一遍完整十二层套件，且不做任何删除。

为什么需要这个：
  1. 本机环境有「**单轮累计删除数超过阈值就拦下来**」的护栏（实测两次：
     77 个文件和 50 个文件都被拦，进程直接没了）。而 tests/test_all.py 自己在
     开头 rmtree 三个输出目录、结尾又 rmtree 一遍 —— 一轮里跑第二遍必被掐断。
     这不是测试失败，是环境护栏，但会让「两个解释器各跑一遍」这条规矩做不成。
  2. 输出目录带时间戳 → 目录本来就不存在 → 测试不会去删，断言也不受上一轮
     残留文件影响（`--chapters 11` 第二次要「全部跳过」，残留文件会干扰）。
  3. 顺带把配置重定向和假站点服务器的生命周期照着 main() 复刻一遍，
     保证跑的就是标准的十二层，不是简化版。
     ⚠ 下面那份 `for name, fn in (...)` 是**手抄**的分层清单（这里不 import
     `test_all.main()`，因为它开头就要 rmtree）。**新增一层必须同步改它** ——
     踩过：加了 PP-OCRv6 层却没登记，套件照跑不误、看着全绿，那一层其实没跑。

产物目录（跑完可自行决定删不删）：
  _t_cli_<HHMMSS> / _t_gui_<HHMMSS> / _t_tr_<HHMMSS>

注：GUI 层里除了交互链路，还包含一道**布局几何判据**（复用
`debug/check_gui_layout.py`）—— 控件「存在、可用、配置正确」都不代表它**看得见**，
tkinter 超出窗口的控件会被静静裁掉。所以这一层要 map 窗口量尺寸，会闪一下。
「试一下」那些按钮的状态恢复也在这一层看着。
"""
from __future__ import annotations

import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(r"D:/workbuddy/club-download")
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import manga18_dl as core  # noqa: E402
import test_all as TA  # noqa: E402

TAG = time.strftime("%H%M%S")
cli_out = ROOT / f"_t_cli_{TAG}"
gui_out = ROOT / f"_t_gui_{TAG}"
tr_out = ROOT / f"_t_tr_{TAG}"


def _noop_rmtree(path, *a, **k):
    print(f"   [跳过清理] {path}")
    return None


# test_all 里 import 的 shutil 跟这里是同一个模块对象，换掉属性即全局生效。
# 产品代码（manga18_*.py）压根不用 rmtree（已 grep 确认），所以停掉是安全的。
shutil.rmtree = _noop_rmtree


def main() -> int:
    srv = TA.start_site()
    url = f"{core.BASE}/manhwa/demo"
    saved_cfg_path = core.default_config_path
    core.default_config_path = lambda: cli_out / "_test_config.json"

    results: dict = {}
    try:
        results["解析器"] = TA.test_parser()
        # SKIP_CLI=1：CLI 层要真下载、会删文件，删除护栏额度用光时先跳过它。
        # CLI 层不依赖 Pillow，两个解释器跑的是同一条码路，跳过不影响「降级」
        # 这件事的结论 —— 依赖 Pillow 的只有 GUI 和翻译两层。
        if os.environ.get("SKIP_CLI") == "1":
            print("\n=== CLI 全流程：按 SKIP_CLI 跳过（不依赖 Pillow，与 venv 下同一码路）===")
        else:
            results["CLI"] = TA.test_cli(url, cli_out)
        try:
            results["GUI"] = TA.test_gui(url, gui_out)
        except Exception as e:  # noqa: BLE001
            print("   GUI 测试异常:", e)
            results["GUI"] = False
        try:
            results["翻译"] = TA.test_translate(tr_out)
        except Exception as e:  # noqa: BLE001
            import traceback
            print("   翻译测试异常:", e)
            traceback.print_exc()
            results["翻译"] = False
        finally:
            core.default_config_path = saved_cfg_path
            TA._stop_server(srv)
    finally:
        try:
            TA._stop_server(srv)
        except Exception:  # noqa: BLE001
            pass

    for name, fn in (
            ("OCR 探针", TA.test_ocr_probe),
            ("OCR 模块", TA.test_ocr_module),
            ("免费翻译", TA.test_freetrans_module),
            ("PaddleOCR", TA.test_paddleocr_module),
            ("PP-OCRv6", TA.test_ppocr_module),
            ("Umi-OCR", TA.test_umi_module),
            ("nhentai离线", TA.test_nhentai_errors),
            ("统一界面布局", TA.test_unified_gui_layout)):
        try:
            results[name] = fn()
        except Exception as e:  # noqa: BLE001
            print(f"   {name} 测试异常:", e)
            results[name] = False

    print("\n" + "=" * 46)
    for k, v in results.items():
        print(f"  {'PASS' if v else 'FAIL'}  {k}")
    print("=" * 46)
    ok = all(results.values())
    print("总体：", "全部通过" if ok else "存在失败")
    print("产物目录：", cli_out.name, gui_out.name, tr_out.name)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
