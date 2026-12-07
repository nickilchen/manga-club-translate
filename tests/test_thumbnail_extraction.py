#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""测试从缩略图 URL 提取 media_id 的功能"""

import re
from collections import Counter

def test_thumbnail_extraction():
    """测试从缩略图 URL 提取 media_id"""
    
    print("=" * 60)
    print("测试从缩略图 URL 提取 media_id")
    print("=" * 60)
    
    # 模拟包含缩略图的 HTML
    test_cases = [
        {
            'name': '标准情况：单个画廊的多个缩略图',
            'html': '''
                <div class="thumb-container">
                    <a href="/g/658455/1/">
                        <img src="https://t.nhentai.net/galleries/2345678/1t.jpg" />
                    </a>
                </div>
                <div class="thumb-container">
                    <a href="/g/658455/2/">
                        <img src="https://t.nhentai.net/galleries/2345678/2t.jpg" />
                    </a>
                </div>
                <div class="thumb-container">
                    <a href="/g/658455/3/">
                        <img src="https://t.nhentai.net/galleries/2345678/3t.jpg" />
                    </a>
                </div>
            ''',
            'expected_media_id': '2345678',
        },
        {
            'name': 'i 服务器的缩略图',
            'html': '''
                <img src="https://i.nhentai.net/galleries/999888/cover.jpg" />
                <img src="https://i.nhentai.net/galleries/999888/1t.jpg" />
            ''',
            'expected_media_id': '999888',
        },
        {
            'name': 'i2 服务器的缩略图',
            'html': '''
                <img src="https://i2.nhentai.net/galleries/123456/thumb.jpg" />
            ''',
            'expected_media_id': '123456',
        },
        {
            'name': '混合：同一个 media_id 出现多次',
            'html': '''
                <img src="https://t.nhentai.net/galleries/111222/1t.jpg" />
                <img src="https://t.nhentai.net/galleries/111222/2t.jpg" />
                <img src="https://t.nhentai.net/galleries/111222/3t.jpg" />
                <img src="https://t.nhentai.net/galleries/111222/cover.jpg" />
            ''',
            'expected_media_id': '111222',
        },
        {
            'name': '边缘情况：页面上有其他画廊的链接',
            'html': '''
                <!-- 当前画廊的缩略图（出现5次） -->
                <img src="https://t.nhentai.net/galleries/555555/1t.jpg" />
                <img src="https://t.nhentai.net/galleries/555555/2t.jpg" />
                <img src="https://t.nhentai.net/galleries/555555/3t.jpg" />
                <img src="https://t.nhentai.net/galleries/555555/4t.jpg" />
                <img src="https://t.nhentai.net/galleries/555555/cover.jpg" />
                
                <!-- 相关推荐的其他画廊（各出现1次） -->
                <img src="https://t.nhentai.net/galleries/666666/cover.jpg" />
                <img src="https://t.nhentai.net/galleries/777777/cover.jpg" />
            ''',
            'expected_media_id': '555555',  # 应该取出现次数最多的
        },
    ]
    
    # 提取逻辑（与 nhentai_dl.py 中的一致）
    thumb_pattern = r'https?://[ti]\d*\.nhentai\.net/galleries/(\d+)/'
    
    passed = 0
    failed = 0
    
    for i, test in enumerate(test_cases, 1):
        print(f"\n测试 {i}: {test['name']}")
        print("-" * 60)
        
        html = test['html']
        expected = test['expected_media_id']
        
        # 提取所有匹配
        thumb_matches = re.findall(thumb_pattern, html)
        
        if thumb_matches:
            # 取出现次数最多的
            media_id_candidates = Counter(thumb_matches)
            media_id = media_id_candidates.most_common(1)[0][0]
            count = media_id_candidates[media_id]
            
            print(f"  找到 {len(thumb_matches)} 个缩略图 URL")
            print(f"  media_id 候选: {dict(media_id_candidates)}")
            print(f"  提取的 media_id: {media_id} (出现 {count} 次)")
            
            if media_id == expected:
                print(f"  ✓ 正确")
                passed += 1
            else:
                print(f"  ✗ 错误: 期望 {expected}, 得到 {media_id}")
                failed += 1
        else:
            print(f"  ✗ 未找到任何缩略图 URL")
            failed += 1
    
    # 总结
    print("\n" + "=" * 60)
    print(f"测试结果: {passed}/{len(test_cases)} 通过")
    print("=" * 60)
    
    if failed == 0:
        print("✓ 所有测试通过！")
        return True
    else:
        print(f"✗ {failed} 个测试失败")
        return False


def test_regex_pattern():
    """测试正则表达式模式"""
    print("\n" + "=" * 60)
    print("测试正则表达式模式")
    print("=" * 60)
    
    pattern = r'https?://[ti]\d*\.nhentai\.net/galleries/(\d+)/'
    
    test_urls = [
        ('https://t.nhentai.net/galleries/123456/1t.jpg', '123456', True),
        ('https://i.nhentai.net/galleries/789012/cover.jpg', '789012', True),
        ('https://i2.nhentai.net/galleries/345678/thumb.jpg', '345678', True),
        ('https://i7.nhentai.net/galleries/999999/1.jpg', '999999', True),
        ('https://example.com/galleries/111111/1.jpg', None, False),
        ('https://nhentai.net/g/222222/', None, False),
    ]
    
    passed = 0
    failed = 0
    
    for url, expected_id, should_match in test_urls:
        m = re.search(pattern, url)
        
        if should_match:
            if m and m.group(1) == expected_id:
                print(f"✓ {url} -> {expected_id}")
                passed += 1
            else:
                print(f"✗ {url} -> 期望 {expected_id}, 得到 {m.group(1) if m else 'None'}")
                failed += 1
        else:
            if not m:
                print(f"✓ {url} -> 不匹配（正确）")
                passed += 1
            else:
                print(f"✗ {url} -> 不应该匹配，但匹配到 {m.group(1)}")
                failed += 1
    
    print(f"\n正则测试: {passed}/{len(test_urls)} 通过")
    return failed == 0


if __name__ == '__main__':
    success1 = test_regex_pattern()
    success2 = test_thumbnail_extraction()
    
    if success1 and success2:
        print("\n✓ 所有测试通过！缩略图提取功能正常。")
        exit(0)
    else:
        print("\n✗ 部分测试失败")
        exit(1)
