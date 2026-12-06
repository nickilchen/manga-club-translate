#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
测试 nhentai 搜索功能
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import nhentai_dl as nh
import manga18_dl as m18


def test_search():
    """测试搜索功能"""
    print("=" * 60)
    print("测试 nhentai 搜索功能")
    print("=" * 60)
    print()
    
    # 创建客户端（需要代理）
    proxy = input("请输入代理地址（直接回车跳过）: ").strip()
    if not proxy:
        proxy = ""
        print("不使用代理（大陆可能无法访问）")
    else:
        print(f"使用代理: {proxy}")
    print()
    
    def log(msg):
        print(f"[LOG] {msg}")
    
    client = m18.Client(proxy=proxy, log=log)
    nhentai = nh.NHentai(client=client, log=log)
    
    # 测试几个搜索关键词
    test_queries = [
        "tag:english",
        "飞机杯女神连线中",
        "artist:shindol",
    ]
    
    query = input(f"输入搜索关键词（直接回车测试 '{test_queries[0]}'）: ").strip()
    if not query:
        query = test_queries[0]
    
    print(f"\n{'=' * 60}")
    print(f"搜索: {query}")
    print('=' * 60)
    
    try:
        # 启用 save_html 保存调试文件
        results = nhentai.search(query, limit=10, save_html=True)
        
        if results:
            print(f"\n找到 {len(results)} 个结果：\n")
            for i, item in enumerate(results, 1):
                print(f"{i}. [{item['id']}] {item['title']}")
                if item.get('pages'):
                    print(f"   {item['pages']} 页")
                print()
        else:
            print("\n未找到结果")
            print("提示：检查 debug/ 目录下保存的 HTML 文件")
    
    except Exception as e:
        print(f"\n✗ 搜索失败: {e}")
        import traceback
        traceback.print_exc()
    
    print()
    print("=" * 60)
    print("测试完成")
    print("提示：如果搜索失败，请检查 debug/ 目录下的 HTML 文件")
    print("=" * 60)


if __name__ == "__main__":
    test_search()
