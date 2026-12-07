#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
测试 nhentai 分页功能
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import nhentai_dl as nh
import manga18_dl as m18


def test_pagination():
    """测试分页功能"""
    print("=" * 60)
    print("测试 nhentai 分页功能")
    print("=" * 60)
    print()
    
    # 配置
    proxy = input("请输入代理地址（直接回车跳过）: ").strip()
    if not proxy:
        proxy = ""
        print("不使用代理（大陆可能无法访问）")
    else:
        print(f"使用代理: {proxy}")
    
    query = input("输入搜索关键词（直接回车使用 'tag:english'）: ").strip()
    if not query:
        query = "tag:english"
    
    print()
    print(f"搜索关键词: {query}")
    print()
    
    def log(msg):
        print(f"[LOG] {msg}")
    
    client = m18.Client(proxy=proxy, log=log)
    nhentai = nh.NHentai(client=client, log=log)
    
    # 测试前3页
    for page in range(1, 4):
        print(f"\n{'=' * 60}")
        print(f"第 {page} 页")
        print('=' * 60)
        
        try:
            results = nhentai.search(query, page=page, limit=10)
            
            if not results:
                print(f"\n第{page}页：未找到结果")
                if page > 1:
                    print("可能已经到最后一页了")
                break
            
            print(f"\n找到 {len(results)} 个结果：\n")
            for i, item in enumerate(results, 1 + (page - 1) * 10):
                print(f"{i}. [{item['id']}] {item['title'][:50]}...")
            
            if len(results) >= 10:
                print(f"\n提示：还有更多结果，继续查看第 {page + 1} 页")
            else:
                print(f"\n提示：这可能是最后一页了")
        
        except Exception as e:
            print(f"\n✗ 第{page}页搜索失败: {e}")
            break
        
        # 只自动测试前2页，避免请求太多
        if page >= 2:
            cont = input("\n继续测试下一页？(y/n): ").strip().lower()
            if cont != 'y':
                break
    
    print()
    print("=" * 60)
    print("测试完成")
    print("=" * 60)


if __name__ == "__main__":
    test_pagination()
