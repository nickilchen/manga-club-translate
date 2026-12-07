#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""分析画廊 HTML 文件，提取 JSON 数据

使用方法：
1. 在浏览器中打开画廊页面（如 https://nhentai.net/g/658455/）
2. 右键 -> 另存为 -> 保存为 HTML 文件
3. 运行：python analyze_gallery_html.py <html文件路径>
"""

import sys
import json
import re
from pathlib import Path

def analyze_html(html_path: Path):
    """分析 HTML 文件"""
    
    print(f"分析文件: {html_path}")
    print("=" * 60)
    
    if not html_path.exists():
        print(f"✗ 文件不存在: {html_path}")
        return
    
    html = html_path.read_text(encoding='utf-8')
    print(f"文件大小: {len(html)} 字节\n")
    
    # 尝试多种 JSON 提取模式
    patterns = [
        (r'window\._gallery\s*=\s*JSON\.parse\("(.+?)"\);', 'window._gallery = JSON.parse("...")'),
        (r'window\._gallery\s*=\s*JSON\.parse\(\'(.+?)\'\);', "window._gallery = JSON.parse('...')"),
        (r'window\._gallery\s*=\s*({.+?});', 'window._gallery = {...}'),
        (r'JSON\.parse\("(.+?)"\)', 'JSON.parse("...")'),
        (r'JSON\.parse\(\'(.+?)\'\)', "JSON.parse('...')"),
    ]
    
    print("尝试提取 JSON 数据:")
    print("-" * 60)
    
    json_data = None
    matched_pattern = None
    
    for pattern, desc in patterns:
        print(f"\n尝试模式: {desc}")
        m = re.search(pattern, html, re.S)
        
        if m:
            print(f"  ✓ 匹配成功")
            json_str = m.group(1)
            print(f"  原始数据长度: {len(json_str)}")
            print(f"  前 200 字符: {json_str[:200]}")
            
            try:
                # 如果已经是 JSON（直接匹配 {...}），不需要解码
                if pattern.startswith('window\._gallery\s*=\s*({'):
                    data = json.loads(json_str)
                else:
                    # 需要解码 unicode 转义
                    decoded = json_str.encode().decode('unicode_escape')
                    data = json.loads(decoded)
                
                json_data = data
                matched_pattern = desc
                print(f"  ✓ JSON 解析成功")
                break
                
            except (json.JSONDecodeError, ValueError) as e:
                print(f"  ✗ JSON 解析失败: {e}")
                # 尝试保存原始数据用于检查
                debug_file = html_path.parent / f"{html_path.stem}_json_raw.txt"
                debug_file.write_text(json_str[:1000], encoding='utf-8')
                print(f"  已保存前1000字符到: {debug_file}")
        else:
            print(f"  ✗ 未匹配")
    
    if not json_data:
        print("\n" + "=" * 60)
        print("✗ 未能提取 JSON 数据")
        print("\n尝试搜索相关标记...")
        
        # 搜索可能的数据标记
        keywords = ['_gallery', 'media_id', 'JSON.parse', 'window.', 'gallery']
        for kw in keywords:
            count = html.count(kw)
            if count > 0:
                print(f"  找到 '{kw}': {count} 次")
                # 找到第一个出现的位置，显示上下文
                idx = html.find(kw)
                if idx >= 0:
                    start = max(0, idx - 50)
                    end = min(len(html), idx + 150)
                    context = html[start:end]
                    print(f"    上下文: ...{context}...")
        
        return
    
    # 成功提取，分析数据
    print("\n" + "=" * 60)
    print(f"✓ 使用模式 '{matched_pattern}' 成功提取数据")
    print("=" * 60)
    
    print("\n关键字段:")
    print(f"  id: {json_data.get('id')}")
    print(f"  media_id: {json_data.get('media_id')}")
    
    title = json_data.get('title', {})
    if isinstance(title, dict):
        print(f"  title.english: {title.get('english', '(无)')}")
        print(f"  title.japanese: {title.get('japanese', '(无)')}")
        print(f"  title.pretty: {title.get('pretty', '(无)')}")
    else:
        print(f"  title: {title}")
    
    images = json_data.get('images', {})
    pages = images.get('pages', [])
    print(f"  页数: {len(pages)}")
    
    if pages:
        print(f"\n前 3 页信息:")
        for i, page in enumerate(pages[:3], 1):
            page_type = page.get('t', '?')
            width = page.get('w', '?')
            height = page.get('h', '?')
            print(f"    第 {i} 页: type={page_type}, size={width}x{height}")
    
    # 生成图片 URL 示例
    media_id = json_data.get('media_id')
    if media_id and pages:
        print(f"\n图片 URL 示例（前 3 页）:")
        
        type_map = {'j': 'jpg', 'p': 'png', 'g': 'gif', 'w': 'webp'}
        
        for i, page in enumerate(pages[:3], 1):
            page_type = page.get('t', 'j')
            ext = type_map.get(page_type, 'jpg')
            url = f"https://i.nhentai.net/galleries/{media_id}/{i}.{ext}"
            print(f"    第 {i} 页: {url}")
    
    # 保存完整 JSON
    json_file = html_path.parent / f"{html_path.stem}_gallery_data.json"
    json_file.write_text(json.dumps(json_data, indent=2, ensure_ascii=False), encoding='utf-8')
    print(f"\n✓ 完整 JSON 已保存到: {json_file}")


if __name__ == '__main__':
    if len(sys.argv) < 2:
        print(__doc__)
        print("\n示例:")
        print("  python analyze_gallery_html.py gallery_658455.html")
        sys.exit(1)
    
    html_path = Path(sys.argv[1])
    analyze_html(html_path)
