#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""测试画廊数据解析逻辑"""

import sys
import json
import re
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import nhentai_dl as nh

def test_json_patterns():
    """测试不同的 JSON 提取模式"""
    
    # 模拟 nhentai 页面中的 JSON 数据格式
    test_cases = [
        {
            'name': '格式1: window._gallery = JSON.parse("...")',
            'html': '''
                <script>
                window._gallery = JSON.parse("{\\"id\\":658455,\\"media_id\\":\\"2345678\\",\\"title\\":{\\"english\\":\\"Test Gallery\\"},\\"images\\":{\\"pages\\":[{\\"t\\":\\"j\\"},{\\"t\\":\\"j\\"}]},\\"tags\\":[]}");
                </script>
            ''',
            'expected_id': 658455,
            'expected_media_id': '2345678',
        },
        {
            'name': '格式2: JSON.parse("...")',
            'html': '''
                <script>
                var data = JSON.parse("{\\"id\\":658455,\\"media_id\\":\\"2345678\\",\\"title\\":{\\"english\\":\\"Test Gallery\\"},\\"images\\":{\\"pages\\":[{\\"t\\":\\"j\\"}]},\\"tags\\":[]}");
                </script>
            ''',
            'expected_id': 658455,
            'expected_media_id': '2345678',
        },
        {
            'name': "格式3: 单引号 JSON.parse('...')",
            'html': """
                <script>
                var data = JSON.parse('{"id":658455,"media_id":"2345678","title":{"english":"Test Gallery"},"images":{"pages":[{"t":"j"}]},"tags":[]}');
                </script>
            """,
            'expected_id': 658455,
            'expected_media_id': '2345678',
        },
    ]
    
    patterns = [
        r'window\._gallery\s*=\s*JSON\.parse\("(.+?)"\);',
        r'window\._gallery\s*=\s*JSON\.parse\(\'(.+?)\'\);',
        r'JSON\.parse\("(.+?)"\)',
        r'JSON\.parse\(\'(.+?)\'\)',
    ]
    
    print("=" * 60)
    print("测试 JSON 提取模式")
    print("=" * 60)
    
    for i, test in enumerate(test_cases, 1):
        print(f"\n测试 {i}: {test['name']}")
        print("-" * 60)
        
        html = test['html']
        found = False
        
        for j, pattern in enumerate(patterns, 1):
            m = re.search(pattern, html, re.S)
            if m:
                print(f"  ✓ 模式 {j} 匹配成功")
                json_str = m.group(1)
                
                try:
                    # 解码 unicode 转义
                    decoded = json_str.encode().decode('unicode_escape')
                    data = json.loads(decoded)
                    
                    extracted_id = data.get('id')
                    extracted_media_id = str(data.get('media_id', ''))
                    
                    print(f"    提取的 id: {extracted_id}")
                    print(f"    提取的 media_id: {extracted_media_id}")
                    
                    # 验证
                    if extracted_id == test['expected_id'] and extracted_media_id == test['expected_media_id']:
                        print(f"    ✓ 数据正确")
                        found = True
                        break
                    else:
                        print(f"    ✗ 数据不匹配")
                        print(f"      期望 id={test['expected_id']}, media_id={test['expected_media_id']}")
                
                except Exception as e:
                    print(f"    ✗ 解析失败: {e}")
        
        if not found:
            print(f"  ✗ 所有模式都未匹配或解析失败")


def test_parse_gallery_data():
    """测试 _parse_gallery_data 方法"""
    print("\n" + "=" * 60)
    print("测试 _parse_gallery_data 方法")
    print("=" * 60)
    
    # 创建测试数据
    test_data = {
        'id': 658455,
        'media_id': 2345678,
        'title': {
            'english': 'Test English Title',
            'japanese': 'テストタイトル',
            'pretty': 'Test Pretty Title'
        },
        'images': {
            'pages': [
                {'t': 'j', 'w': 1200, 'h': 1600},
                {'t': 'p', 'w': 1200, 'h': 1600},
                {'t': 'j', 'w': 1200, 'h': 1600},
            ]
        },
        'tags': [
            {'type': 'artist', 'name': 'test-artist'},
            {'type': 'language', 'name': 'english'},
            {'type': 'tag', 'name': 'test-tag'},
        ]
    }
    
    client = nh.NHentai(log=print)
    
    try:
        gallery = client._parse_gallery_data(test_data)
        
        print(f"\n解析结果:")
        print(f"  id: {gallery.id}")
        print(f"  media_id: {gallery.media_id}")
        print(f"  title: {gallery.title}")
        print(f"  title_en: {gallery.title_en}")
        print(f"  title_jp: {gallery.title_jp}")
        print(f"  pages: {gallery.pages}")
        print(f"  page_types: {gallery.page_types}")
        print(f"  artists: {gallery.artists}")
        print(f"  languages: {gallery.languages}")
        print(f"  tags: {gallery.tags}")
        
        # 验证
        assert gallery.id == 658455, f"id 不匹配: {gallery.id}"
        assert gallery.media_id == '2345678', f"media_id 不匹配: {gallery.media_id}"
        assert gallery.pages == 3, f"pages 不匹配: {gallery.pages}"
        assert len(gallery.page_types) == 3, f"page_types 长度不匹配: {len(gallery.page_types)}"
        assert gallery.page_types == ['j', 'p', 'j'], f"page_types 不匹配: {gallery.page_types}"
        
        print(f"\n✓ 所有验证通过")
        
    except Exception as e:
        print(f"\n✗ 解析失败: {e}")
        import traceback
        traceback.print_exc()


def test_page_url_generation():
    """测试图片 URL 生成"""
    print("\n" + "=" * 60)
    print("测试图片 URL 生成")
    print("=" * 60)
    
    # 创建测试画廊
    gallery = nh.Gallery(
        id=658455,
        media_id='2345678',
        title='Test Gallery',
        pages=3,
        page_types=['j', 'p', 'j']
    )
    
    client = nh.NHentai(log=print)
    
    print(f"\n画廊信息:")
    print(f"  id: {gallery.id}")
    print(f"  media_id: {gallery.media_id}")
    print(f"  pages: {gallery.pages}")
    
    print(f"\n生成的图片 URL:")
    for i in range(1, gallery.pages + 1):
        url = client.page_url(gallery, i)
        print(f"  第 {i} 页: {url}")
        
        # 验证 URL 格式
        expected_ext = nh.type_to_ext(gallery.page_types[i-1])
        assert url.endswith(f"/{gallery.media_id}/{i}.{expected_ext}"), f"URL 格式错误: {url}"
    
    print(f"\n✓ 所有 URL 格式正确")


def test_media_id_mismatch():
    """测试 gallery_id 和 media_id 不匹配的情况"""
    print("\n" + "=" * 60)
    print("测试 gallery_id ≠ media_id 的情况")
    print("=" * 60)
    
    test_cases = [
        {'gallery_id': 658455, 'media_id': '2345678'},
        {'gallery_id': 123456, 'media_id': '999999'},
        {'gallery_id': 100000, 'media_id': '100001'},
    ]
    
    for test in test_cases:
        print(f"\n测试: gallery_id={test['gallery_id']}, media_id={test['media_id']}")
        
        gallery = nh.Gallery(
            id=test['gallery_id'],
            media_id=test['media_id'],
            title='Test',
            pages=1,
            page_types=['j']
        )
        
        client = nh.NHentai(log=lambda x: None)
        url = client.page_url(gallery, 1)
        
        # URL 应该使用 media_id，而不是 gallery_id
        if f"/{test['media_id']}/" in url:
            print(f"  ✓ URL 正确使用 media_id: {url}")
        else:
            print(f"  ✗ URL 错误: {url}")
            print(f"    应包含 media_id={test['media_id']}")


if __name__ == '__main__':
    print("nhentai 画廊数据解析测试")
    print()
    
    test_json_patterns()
    test_parse_gallery_data()
    test_page_url_generation()
    test_media_id_mismatch()
    
    print("\n" + "=" * 60)
    print("✓ 所有测试完成")
    print("=" * 60)
