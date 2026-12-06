#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""测试真实的 658455 画廊是否下载正确"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import nhentai_dl as nh

def test_with_fake_html():
    """使用模拟的 HTML 测试 JSON 提取"""
    
    # 模拟一个错误的情况：如果页面的 JSON 中 media_id 和 gallery_id 不一致
    fake_html_wrong = '''
    <script>
    window._gallery = JSON.parse("{\\"id\\":658455,\\"media_id\\":\\"999999\\",\\"title\\":{\\"english\\":\\"Wrong Gallery\\"},\\"images\\":{\\"pages\\":[{\\"t\\":\\"j\\"}]},\\"tags\\":[]}");
    </script>
    '''
    
    # 正确的情况：假设 658455 的真实 media_id 应该是某个特定值
    fake_html_correct = '''
    <script>
    window._gallery = JSON.parse("{\\"id\\":658455,\\"media_id\\":\\"658455\\",\\"title\\":{\\"english\\":\\"Correct Gallery\\"},\\"images\\":{\\"pages\\":[{\\"t\\":\\"j\\"}]},\\"tags\\":[]}");
    </script>
    '''
    
    print("=" * 60)
    print("测试 JSON 提取逻辑")
    print("=" * 60)
    
    import re
    import json
    
    # 测试提取逻辑
    patterns = [
        r'window\._gallery\s*=\s*JSON\.parse\("(.+?)"\);',
        r'window\._gallery\s*=\s*JSON\.parse\(\'(.+?)\'\);',
        r'JSON\.parse\("(.+?)"\)',
        r'JSON\.parse\(\'(.+?)\'\)',
    ]
    
    for test_name, html in [("错误的 media_id", fake_html_wrong), ("正确的 media_id", fake_html_correct)]:
        print(f"\n测试场景: {test_name}")
        print("-" * 60)
        
        for i, pattern in enumerate(patterns, 1):
            m = re.search(pattern, html, re.S)
            if m:
                print(f"✓ 模式 {i} 匹配成功")
                json_str = m.group(1)
                
                try:
                    decoded = json_str.encode().decode('unicode_escape')
                    data = json.loads(decoded)
                    
                    gallery_id = data.get('id')
                    media_id = str(data.get('media_id', ''))
                    title = data.get('title', {}).get('english', '')
                    
                    print(f"  gallery_id: {gallery_id}")
                    print(f"  media_id: {media_id}")
                    print(f"  title: {title}")
                    
                    # 生成图片 URL
                    url = f"https://i.nhentai.net/galleries/{media_id}/1.jpg"
                    print(f"  第1页 URL: {url}")
                    
                    if gallery_id != int(media_id):
                        print(f"  ⚠ 注意: gallery_id ({gallery_id}) ≠ media_id ({media_id})")
                    
                    break
                    
                except Exception as e:
                    print(f"  ✗ 解析失败: {e}")


def show_current_behavior():
    """展示当前代码的行为"""
    print("\n" + "=" * 60)
    print("当前代码行为分析")
    print("=" * 60)
    
    print("""
当用户下载 https://nhentai.net/g/658455/ 时：

1. 程序访问该页面
2. 从页面中提取 JSON 数据：
   {
     "id": 658455,           ← gallery_id（URL中的ID）
     "media_id": XXXXXXX,    ← media_id（实际用于图片URL的ID）
     ...
   }
   
3. 生成图片 URL：
   https://i.nhentai.net/galleries/{media_id}/1.jpg
   
4. 如果 media_id 提取错误，就会下载错误的画廊

**关键问题**：
- 您说下载的内容不对，说明提取到的 media_id 不正确
- 可能的原因：
  a) JSON 提取失败，使用了默认值
  b) 正则表达式没有匹配到正确的数据
  c) 页面结构与预期不符

**需要验证**：
1. 实际页面的 HTML 结构是什么样的？
2. 真实的 media_id 是多少？
3. 当前代码提取到的是什么？
""")


def suggest_debug_steps():
    """建议调试步骤"""
    print("\n" + "=" * 60)
    print("调试步骤建议")
    print("=" * 60)
    
    print("""
为了找出问题，请按以下步骤操作：

方法 1：使用 --debug 选项
-------------------------
python nhentai_dl.py download 658455 --debug --proxy http://127.0.0.1:7890

这会保存 HTML 到 debug/nhentai_gallery_658455.html
然后运行：
python analyze_gallery_html.py debug/nhentai_gallery_658455.html

查看输出的 gallery_id 和 media_id 是否匹配


方法 2：手动保存页面
-------------------
1. 在浏览器中打开 https://nhentai.net/g/658455/
2. 右键 -> 另存为 -> 保存完整网页（HTML）
3. 运行: python analyze_gallery_html.py 保存的文件.html
4. 查看输出的 media_id

对比：
- 浏览器地址栏的 ID: 658455
- 页面上显示的第一张图片的实际 URL
- 提取到的 media_id

如果三者不一致，说明提取逻辑有问题


方法 3：检查浏览器网络请求
------------------------
1. 打开浏览器开发者工具（F12）
2. 切换到 Network 标签
3. 访问 https://nhentai.net/g/658455/
4. 在 Network 中找到第一张图片的请求
5. 查看图片 URL，例如：
   https://i.nhentai.net/galleries/2345678/1.jpg
                                  ^^^^^^^^
                                  这就是真实的 media_id

然后对比程序提取到的 media_id 是否一致
""")


if __name__ == '__main__':
    test_with_fake_html()
    show_current_behavior()
    suggest_debug_steps()
