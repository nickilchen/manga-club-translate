#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""调试脚本：检查画廊 658455 的数据提取"""

import sys
import json
import re
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import nhentai_dl as nh
import manga18_dl as m18

def debug_gallery(gallery_id: int, proxy: str = ""):
    """调试画廊数据提取"""
    print(f"{'=' * 60}")
    print(f"调试画廊 {gallery_id}")
    print(f"{'=' * 60}\n")
    
    # 创建客户端
    client = nh.NHentai(proxy=proxy)
    
    # 获取页面 HTML
    url = f"{nh.BASE}/g/{gallery_id}/"
    print(f"正在获取页面: {url}")
    
    try:
        html = client.client.get_text(url, referer=nh.BASE + "/")
        print(f"✓ 页面获取成功，大小: {len(html)} 字节\n")
        
        # 保存 HTML 以便检查
        debug_file = Path(__file__).parent / f"debug_gallery_{gallery_id}.html"
        debug_file.write_text(html, encoding='utf-8')
        print(f"✓ HTML 已保存到: {debug_file}\n")
        
    except Exception as e:
        print(f"✗ 页面获取失败: {e}")
        return
    
    # 提取 JSON 数据
    print("正在提取 JSON 数据...")
    print("-" * 60)
    
    # 方法 1：JSON.parse
    pattern1 = r'JSON\.parse\(["\'](.+?)["\']\)'
    m1 = re.search(pattern1, html, re.S)
    if m1:
        print(f"✓ 找到 JSON.parse 模式")
        json_escaped = m1.group(1)
        print(f"  原始字符串长度: {len(json_escaped)}")
        print(f"  前100字符: {json_escaped[:100]}")
        
        try:
            json_str = json_escaped.encode().decode('unicode_escape')
            data = json.loads(json_str)
            print(f"✓ JSON 解析成功\n")
            
            print("提取的关键数据:")
            print(f"  gallery id: {data.get('id')}")
            print(f"  media_id: {data.get('media_id')}")
            print(f"  title.english: {data.get('title', {}).get('english', '')}")
            print(f"  title.japanese: {data.get('title', {}).get('japanese', '')}")
            print(f"  pages: {len(data.get('images', {}).get('pages', []))}")
            
            # 检查页面类型
            pages = data.get('images', {}).get('pages', [])
            if pages:
                print(f"  第1页类型: {pages[0].get('t', '?')}")
                print(f"  第1页宽高: {pages[0].get('w', '?')} x {pages[0].get('h', '?')}")
            
            # 测试生成图片URL
            media_id = str(data.get('media_id', ''))
            if media_id and pages:
                img_type = pages[0].get('t', 'j')
                ext = nh.type_to_ext(img_type)
                img_url = f"{nh.IMG_SERVERS[0]}/galleries/{media_id}/1.{ext}"
                print(f"\n测试图片URL（第1页）:")
                print(f"  {img_url}")
                
                # 检查图片是否存在
                try:
                    if client.client.exists(img_url, referer=url):
                        print(f"  ✓ 图片URL有效")
                    else:
                        print(f"  ✗ 图片URL无效（404）")
                except Exception as e:
                    print(f"  ? 无法检查图片: {e}")
            
        except (json.JSONDecodeError, ValueError) as e:
            print(f"✗ JSON 解析失败: {e}")
    else:
        print("✗ 未找到 JSON.parse 模式")
    
    print()
    
    # 方法 2：window._gallery
    pattern2 = r'window\._gallery\s*=\s*JSON\.parse\("(.+?)"\)'
    m2 = re.search(pattern2, html, re.S)
    if m2:
        print(f"✓ 找到 window._gallery 模式")
        # ... 类似处理
    else:
        print("✗ 未找到 window._gallery 模式")
    
    print()
    
    # 使用实际的 load_gallery 方法
    print("使用 load_gallery 方法:")
    print("-" * 60)
    
    try:
        gallery = client.load_gallery(gallery_id)
        print(f"✓ 加载成功")
        print(f"  id: {gallery.id}")
        print(f"  media_id: {gallery.media_id}")
        print(f"  title: {gallery.title}")
        print(f"  pages: {gallery.pages}")
        print(f"  page_types: {gallery.page_types[:5]}" + ("..." if len(gallery.page_types) > 5 else ""))
        
        # 生成前3页的URL
        print(f"\n前3页图片URL:")
        for i in range(1, min(4, gallery.pages + 1)):
            url = client.page_url(gallery, i)
            print(f"  第{i}页: {url}")
        
    except Exception as e:
        print(f"✗ 加载失败: {e}")
        import traceback
        traceback.print_exc()
    
    print()


if __name__ == '__main__':
    import argparse
    
    parser = argparse.ArgumentParser(description="调试 nhentai 画廊数据提取")
    parser.add_argument('gallery_id', type=int, nargs='?', default=658455,
                        help='画廊ID（默认：658455）')
    parser.add_argument('--proxy', default='http://127.0.0.1:7890',
                        help='代理服务器（默认：http://127.0.0.1:7890）')
    
    args = parser.parse_args()
    
    debug_gallery(args.gallery_id, args.proxy)
