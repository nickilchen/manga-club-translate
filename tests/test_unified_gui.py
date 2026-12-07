#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
unified_gui.py 模块测试
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

def test_imports():
    """测试所有必要的导入"""
    print("测试导入...")
    
    try:
        import tkinter as tk
        from tkinter import ttk
        print("  ✓ tkinter 可用")
    except ImportError as e:
        print(f"  ✗ tkinter 不可用: {e}")
        return False
    
    try:
        import manga18_dl
        print("  ✓ manga18_dl 可用")
    except ImportError as e:
        print(f"  ✗ manga18_dl 不可用: {e}")
        return False
    
    try:
        import nhentai_dl
        print("  ✓ nhentai_dl 可用")
    except ImportError as e:
        print(f"  ✗ nhentai_dl 不可用: {e}")
        return False
    
    try:
        import unified_gui
        print("  ✓ unified_gui 可用")
    except ImportError as e:
        print(f"  ✗ unified_gui 不可用: {e}")
        return False
    
    print("✓ 所有导入测试通过\n")
    return True


def test_classes():
    """测试类是否可以实例化"""
    print("测试类结构...")
    
    try:
        import unified_gui
        import queue
        
        # 测试 Manga18Tab
        import tkinter as tk
        root = tk.Tk()
        root.withdraw()  # 隐藏窗口
        
        msg_q = queue.Queue()
        def log_fn(msg):
            pass
        
        frame = tk.Frame(root)
        m18_tab = unified_gui.Manga18Tab(frame, msg_q, log_fn)
        print("  ✓ Manga18Tab 可以实例化")
        
        # 测试 NHentaiTab
        frame2 = tk.Frame(root)
        nh_tab = unified_gui.NHentaiTab(frame2, msg_q, log_fn)
        print("  ✓ NHentaiTab 可以实例化")
        
        root.destroy()
        print("✓ 类结构测试通过\n")
        return True
        
    except Exception as e:
        print(f"  ✗ 类结构测试失败: {e}")
        import traceback
        traceback.print_exc()
        return False


def test_helper_functions():
    """测试辅助函数"""
    print("测试辅助函数...")
    
    try:
        import unified_gui
        
        # 测试 DPI 函数
        scale = unified_gui._dpi_scale()
        assert isinstance(scale, float)
        assert scale > 0
        print(f"  ✓ _dpi_scale() 返回: {scale}")
        
        scale2 = unified_gui.enable_dpi_awareness()
        assert isinstance(scale2, float)
        assert scale2 > 0
        print(f"  ✓ enable_dpi_awareness() 返回: {scale2}")
        
        print("✓ 辅助函数测试通过\n")
        return True
        
    except Exception as e:
        print(f"  ✗ 辅助函数测试失败: {e}")
        import traceback
        traceback.print_exc()
        return False


def run_all_tests():
    """运行所有测试"""
    print("=" * 60)
    print("unified_gui.py 模块测试")
    print("=" * 60)
    print()
    
    tests = [
        test_imports,
        test_classes,
        test_helper_functions,
    ]
    
    passed = 0
    for test in tests:
        try:
            if test():
                passed += 1
        except Exception as e:
            print(f"✗ 测试异常: {e}")
            import traceback
            traceback.print_exc()
    
    print("=" * 60)
    if passed == len(tests):
        print(f"✓ 所有测试通过！({passed}/{len(tests)})")
        print("=" * 60)
        return 0
    else:
        print(f"✗ 部分测试失败 ({passed}/{len(tests)})")
        print("=" * 60)
        return 1


if __name__ == "__main__":
    sys.exit(run_all_tests())
