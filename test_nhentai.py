#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
nhentai_dl 模块测试
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import nhentai_dl as nh


def test_extract_gallery_id():
    """测试画廊 ID 提取"""
    print("测试画廊 ID 提取...")
    
    tests = [
        ("177013", 177013),
        ("https://nhentai.net/g/177013/", 177013),
        ("https://nhentai.net/g/123456/", 123456),
        ("123", 123),
        ("invalid", None),
    ]
    
    for input_val, expected in tests:
        result = nh.extract_gallery_id(input_val)
        status = "✓" if result == expected else "✗"
        print(f"  {status} {input_val!r} -> {result} (期望: {expected})")
        assert result == expected, f"Failed for {input_val}"
    
    print("✓ 画廊 ID 提取测试通过\n")


def test_type_to_ext():
    """测试图片类型转换"""
    print("测试图片类型转换...")
    
    tests = [
        ("j", "jpg"),
        ("p", "png"),
        ("g", "gif"),
        ("w", "webp"),
        ("x", "jpg"),  # 未知类型默认 jpg
    ]
    
    for input_val, expected in tests:
        result = nh.type_to_ext(input_val)
        status = "✓" if result == expected else "✗"
        print(f"  {status} {input_val!r} -> {result}")
        assert result == expected
    
    print("✓ 图片类型转换测试通过\n")


def test_gallery_structure():
    """测试 Gallery 数据结构"""
    print("测试 Gallery 数据结构...")
    
    gallery = nh.Gallery(
        id=123456,
        media_id="789012",
        title="Test Gallery",
        pages=10,
    )
    
    assert gallery.id == 123456
    assert gallery.media_id == "789012"
    assert gallery.title == "Test Gallery"
    assert gallery.pages == 10
    assert gallery.tags == []
    assert gallery.artists == []
    assert gallery.languages == []
    assert gallery.page_types == []
    
    print("  ✓ Gallery 结构正确")
    print("✓ Gallery 数据结构测试通过\n")


def test_page_url_generation():
    """测试图片 URL 生成"""
    print("测试图片 URL 生成...")
    
    gallery = nh.Gallery(
        id=123456,
        media_id="789012",
        title="Test",
        pages=3,
        page_types=["j", "p", "w"],
    )
    
    client = nh.NHentai()
    
    # 测试第一页
    url1 = client.page_url(gallery, 1, 0)
    expected1 = "https://i.nhentai.net/galleries/789012/1.jpg"
    assert url1 == expected1, f"Expected {expected1}, got {url1}"
    print(f"  ✓ 第1页: {url1}")
    
    # 测试第二页（PNG）
    url2 = client.page_url(gallery, 2, 0)
    expected2 = "https://i.nhentai.net/galleries/789012/2.png"
    assert url2 == expected2, f"Expected {expected2}, got {url2}"
    print(f"  ✓ 第2页: {url2}")
    
    # 测试第三页（WebP）
    url3 = client.page_url(gallery, 3, 0)
    expected3 = "https://i.nhentai.net/galleries/789012/3.webp"
    assert url3 == expected3, f"Expected {expected3}, got {url3}"
    print(f"  ✓ 第3页: {url3}")
    
    # 测试不同服务器
    url4 = client.page_url(gallery, 1, 1)
    expected4 = "https://i2.nhentai.net/galleries/789012/1.jpg"
    assert url4 == expected4, f"Expected {expected4}, got {url4}"
    print(f"  ✓ 服务器2: {url4}")
    
    print("✓ 图片 URL 生成测试通过\n")


def test_download_result():
    """测试下载结果结构"""
    print("测试下载结果结构...")
    
    gallery = nh.Gallery(id=123, media_id="456", title="Test", pages=10)
    
    # 成功场景
    result1 = nh.DownloadResult(gallery=gallery, ok=10, fail=0, total=10)
    assert result1.success is True
    print("  ✓ 成功场景")
    
    # 失败场景
    result2 = nh.DownloadResult(gallery=gallery, ok=5, fail=5, total=10)
    assert result2.success is False
    print("  ✓ 失败场景")
    
    # 错误场景
    result3 = nh.DownloadResult(gallery=gallery, error="Network error")
    assert result3.success is False
    print("  ✓ 错误场景")
    
    print("✓ 下载结果结构测试通过\n")


def run_all_tests():
    """运行所有测试"""
    print("=" * 60)
    print("nhentai_dl 模块测试")
    print("=" * 60)
    print()
    
    try:
        test_extract_gallery_id()
        test_type_to_ext()
        test_gallery_structure()
        test_page_url_generation()
        test_download_result()
        
        print("=" * 60)
        print("✓ 所有测试通过！")
        print("=" * 60)
        return 0
        
    except AssertionError as e:
        print(f"\n✗ 测试失败: {e}")
        import traceback
        traceback.print_exc()
        return 1
    except Exception as e:
        print(f"\n✗ 测试异常: {e}")
        import traceback
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(run_all_tests())
