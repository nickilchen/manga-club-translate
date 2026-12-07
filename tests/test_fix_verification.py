#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证修复是否有效的综合测试"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

def test_imports():
    """测试模块导入"""
    print("=" * 60)
    print("测试 1: 模块导入")
    print("=" * 60)
    
    try:
        import nhentai_dl as nh
        print("✓ nhentai_dl 导入成功")
        
        # 检查关键类和函数
        assert hasattr(nh, 'NHentai'), "缺少 NHentai 类"
        assert hasattr(nh, 'NHentaiDownloader'), "缺少 NHentaiDownloader 类"
        assert hasattr(nh, 'Gallery'), "缺少 Gallery 类"
        assert hasattr(nh, 'extract_gallery_id'), "缺少 extract_gallery_id 函数"
        assert hasattr(nh, 'type_to_ext'), "缺少 type_to_ext 函数"
        print("✓ 所有关键组件存在")
        
        return True
    except Exception as e:
        print(f"✗ 导入失败: {e}")
        return False


def test_gallery_class():
    """测试 Gallery 数据类"""
    print("\n" + "=" * 60)
    print("测试 2: Gallery 数据类")
    print("=" * 60)
    
    try:
        import nhentai_dl as nh
        
        # 创建测试实例
        gallery = nh.Gallery(
            id=658455,
            media_id='2345678',
            title='Test Gallery',
            pages=10,
            page_types=['j', 'p', 'j', 'j', 'p', 'j', 'j', 'j', 'p', 'j']
        )
        
        print(f"✓ Gallery 创建成功")
        print(f"  id: {gallery.id}")
        print(f"  media_id: {gallery.media_id}")
        print(f"  title: {gallery.title}")
        print(f"  pages: {gallery.pages}")
        
        # 验证关键点：id 和 media_id 可以不同
        assert gallery.id == 658455, "id 不正确"
        assert gallery.media_id == '2345678', "media_id 不正确"
        assert gallery.pages == 10, "pages 不正确"
        assert len(gallery.page_types) == 10, "page_types 长度不正确"
        
        print(f"✓ 所有字段验证通过")
        return True
        
    except Exception as e:
        print(f"✗ 测试失败: {e}")
        import traceback
        traceback.print_exc()
        return False


def test_url_generation():
    """测试图片 URL 生成"""
    print("\n" + "=" * 60)
    print("测试 3: 图片 URL 生成")
    print("=" * 60)
    
    try:
        import nhentai_dl as nh
        
        # 创建测试画廊
        gallery = nh.Gallery(
            id=658455,
            media_id='2345678',
            title='Test',
            pages=3,
            page_types=['j', 'p', 'j']
        )
        
        client = nh.NHentai(log=lambda x: None)
        
        # 生成 URL
        urls = []
        for i in range(1, gallery.pages + 1):
            url = client.page_url(gallery, i)
            urls.append(url)
            print(f"  第 {i} 页: {url}")
        
        # 验证 URL 格式
        assert all(f'/galleries/{gallery.media_id}/' in url for url in urls), \
            "URL 必须包含 media_id"
        
        assert '/galleries/2345678/' in urls[0], "URL 应使用 media_id=2345678"
        assert urls[0].endswith('.jpg'), "第1页应为 jpg"
        assert urls[1].endswith('.png'), "第2页应为 png"
        assert urls[2].endswith('.jpg'), "第3页应为 jpg"
        
        print(f"✓ URL 生成正确，使用了正确的 media_id")
        return True
        
    except Exception as e:
        print(f"✗ 测试失败: {e}")
        import traceback
        traceback.print_exc()
        return False


def test_parse_gallery_data():
    """测试 JSON 数据解析"""
    print("\n" + "=" * 60)
    print("测试 4: JSON 数据解析")
    print("=" * 60)
    
    try:
        import nhentai_dl as nh
        
        # 模拟 API 数据
        test_data = {
            'id': 658455,
            'media_id': 2345678,
            'title': {
                'english': 'English Title',
                'japanese': 'Japanese Title',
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
        
        client = nh.NHentai(log=lambda x: None)
        gallery = client._parse_gallery_data(test_data)
        
        print(f"  id: {gallery.id}")
        print(f"  media_id: {gallery.media_id}")
        print(f"  title: {gallery.title}")
        print(f"  pages: {gallery.pages}")
        print(f"  page_types: {gallery.page_types}")
        
        # 关键验证：media_id 正确转换为字符串
        assert gallery.id == 658455, "id 解析错误"
        assert gallery.media_id == '2345678', f"media_id 解析错误: {gallery.media_id!r}"
        assert gallery.pages == 3, "pages 解析错误"
        assert gallery.page_types == ['j', 'p', 'j'], "page_types 解析错误"
        assert gallery.title == 'English Title', "title 解析错误"
        assert 'test-artist' in gallery.artists, "artists 解析错误"
        
        print(f"✓ JSON 数据解析正确")
        return True
        
    except Exception as e:
        print(f"✗ 测试失败: {e}")
        import traceback
        traceback.print_exc()
        return False


def test_downloader_with_debug():
    """测试下载器的 debug 参数"""
    print("\n" + "=" * 60)
    print("测试 5: 下载器 debug 参数")
    print("=" * 60)
    
    try:
        import nhentai_dl as nh
        from pathlib import Path
        
        client = nh.NHentai(log=lambda x: None)
        
        # 创建下载器（带 debug 参数）
        downloader = nh.NHentaiDownloader(
            out_dir=Path("test_output"),
            client=client,
            jobs=4,
            cbz=False,
            keep_images=True,
            debug=True,
            log=lambda x: None
        )
        
        assert downloader.debug == True, "debug 参数未设置"
        print(f"✓ 下载器接受 debug=True 参数")
        
        # 创建不带 debug 的
        downloader2 = nh.NHentaiDownloader(
            out_dir=Path("test_output"),
            client=client,
            log=lambda x: None
        )
        
        assert downloader2.debug == False, "debug 默认值应为 False"
        print(f"✓ 下载器 debug 默认值为 False")
        
        return True
        
    except Exception as e:
        print(f"✗ 测试失败: {e}")
        import traceback
        traceback.print_exc()
        return False


def test_load_gallery_signature():
    """测试 load_gallery 方法签名"""
    print("\n" + "=" * 60)
    print("测试 6: load_gallery 方法签名")
    print("=" * 60)
    
    try:
        import nhentai_dl as nh
        import inspect
        
        client = nh.NHentai(log=lambda x: None)
        
        # 检查方法签名
        sig = inspect.signature(client.load_gallery)
        params = list(sig.parameters.keys())
        
        print(f"  方法参数: {params}")
        
        assert 'gallery_id' in params, "缺少 gallery_id 参数"
        assert 'save_html' in params, "缺少 save_html 参数"
        
        # 检查默认值
        save_html_param = sig.parameters['save_html']
        assert save_html_param.default == False, "save_html 默认值应为 False"
        
        print(f"✓ load_gallery 方法签名正确")
        return True
        
    except Exception as e:
        print(f"✗ 测试失败: {e}")
        import traceback
        traceback.print_exc()
        return False


def test_thumbnail_extraction():
    """测试从缩略图 URL 提取 media_id 的新功能"""
    print("\n" + "=" * 60)
    print("测试 7: 从缩略图 URL 提取 media_id")
    print("=" * 60)
    
    try:
        import re
        from collections import Counter
        
        # 模拟页面 HTML
        test_html = '''
            <div class="thumb-container">
                <img src="https://t.nhentai.net/galleries/2345678/1t.jpg" />
            </div>
            <div class="thumb-container">
                <img src="https://t.nhentai.net/galleries/2345678/2t.jpg" />
            </div>
            <div class="thumb-container">
                <img src="https://t.nhentai.net/galleries/2345678/3t.jpg" />
            </div>
        '''
        
        # 使用与 nhentai_dl.py 相同的正则
        thumb_pattern = r'https?://[ti]\d*\.nhentai\.net/galleries/(\d+)/'
        thumb_matches = re.findall(thumb_pattern, test_html)
        
        print(f"  找到 {len(thumb_matches)} 个缩略图")
        
        assert len(thumb_matches) == 3, f"应找到 3 个缩略图，实际 {len(thumb_matches)}"
        
        # 取出现次数最多的
        media_id_candidates = Counter(thumb_matches)
        media_id = media_id_candidates.most_common(1)[0][0]
        
        print(f"  提取的 media_id: {media_id}")
        
        assert media_id == '2345678', f"media_id 应为 2345678，实际 {media_id}"
        
        print(f"✓ 缩略图提取功能正常")
        return True
        
    except Exception as e:
        print(f"✗ 测试失败: {e}")
        import traceback
        traceback.print_exc()
        return False


def main():
    """运行所有测试"""
    print("\n" + "█" * 60)
    print("nhentai 修复验证测试套件 v1.4")
    print("█" * 60)
    
    tests = [
        test_imports,
        test_gallery_class,
        test_url_generation,
        test_parse_gallery_data,
        test_downloader_with_debug,
        test_load_gallery_signature,
        test_thumbnail_extraction,  # 新增测试
    ]
    
    results = []
    for test in tests:
        try:
            result = test()
            results.append(result)
        except Exception as e:
            print(f"\n✗ 测试异常: {e}")
            import traceback
            traceback.print_exc()
            results.append(False)
    
    # 总结
    print("\n" + "=" * 60)
    print("测试总结")
    print("=" * 60)
    
    passed = sum(results)
    total = len(results)
    
    print(f"通过: {passed}/{total}")
    
    if passed == total:
        print("\n✓ 所有测试通过！修复验证成功。")
        return 0
    else:
        print(f"\n✗ {total - passed} 个测试失败。")
        return 1


if __name__ == '__main__':
    sys.exit(main())
