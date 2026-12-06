# 修复：下载内容不匹配问题

## 问题描述

用户报告：选择下载 `https://nhentai.net/g/658455/`，但实际下载的漫画和实际的不一样。

## 问题原因

### 技术背景

nhentai.net 使用两个不同的 ID：

1. **Gallery ID**（画廊ID）
   - 显示在 URL 中：`https://nhentai.net/g/658455/`
   - 用于访问画廊页面
   - 例如：658455

2. **Media ID**（媒体ID）
   - 用于构造图片 URL：`https://i.nhentai.net/galleries/2345678/1.jpg`
   - **不等于 Gallery ID**
   - 必须从画廊页面的 JSON 数据中提取
   - 例如：2345678

### 根本原因

当 JSON 数据提取失败时，程序可能会错误地使用 Gallery ID 作为 Media ID，导致：
- 构造了错误的图片 URL
- 下载了完全不同的画廊内容

## 解决方案

### 1. 增强 JSON 提取逻辑

**修改文件**：`nhentai_dl.py` - `load_gallery()` 方法

**改进**：
- 支持 4 种不同的正则表达式模式
- 按优先级尝试匹配
- 添加详细的日志输出

```python
patterns = [
    r'window\._gallery\s*=\s*JSON\.parse\("(.+?)"\);',
    r'window\._gallery\s*=\s*JSON\.parse\(\'(.+?)\'\);',
    r'JSON\.parse\("(.+?)"\)',
    r'JSON\.parse\(\'(.+?)\'\)',
]
```

### 2. 添加调试功能

**新增参数**：`--debug`
```bash
python nhentai_dl.py download 658455 --debug --proxy http://127.0.0.1:7890
```

功能：
- 保存 HTML 文件到 `debug/` 目录
- 文件名：`nhentai_gallery_{gallery_id}.html`
- 用于离线分析和故障排查

### 3. 添加日志输出

**成功提取时的日志**：
```
正在加载画廊信息: 658455
  使用模式匹配到 JSON 数据
  ✓ 从 JSON 提取: gallery_id=658455, media_id=2345678
标题: Example Gallery
页数: 27
```

**关键信息**：
- `gallery_id`：URL 中的 ID
- `media_id`：实际用于图片 URL 的 ID
- 这两个值通常不同！

### 4. 创建分析工具

**新文件**：`analyze_gallery_html.py`

**用途**：离线分析画廊页面

**使用方法**：
1. 在浏览器中访问画廊页面
2. 右键 -> 另存为 -> 保存为 HTML
3. 运行分析工具：
   ```bash
   python analyze_gallery_html.py gallery_658455.html
   ```

**输出**：
- 提取的 gallery_id 和 media_id
- 生成的图片 URL 示例
- 完整的 JSON 数据（保存为 .json 文件）

### 5. 创建测试脚本

**新文件**：`test_gallery_parse.py`

**用途**：单元测试，验证解析逻辑

**测试内容**：
- JSON 提取模式匹配
- `_parse_gallery_data()` 方法
- 图片 URL 生成
- gallery_id ≠ media_id 的情况

## 使用指南

### 方法 1：直接下载（推荐）

```bash
python nhentai_dl.py download 658455 --proxy http://127.0.0.1:7890
```

查看日志输出，确认 `media_id` 正确提取。

### 方法 2：带调试信息下载

```bash
python nhentai_dl.py download 658455 --debug --proxy http://127.0.0.1:7890
```

会保存 HTML 到 `debug/nhentai_gallery_658455.html`

### 方法 3：使用快速检查工具

双击 `quick_check_gallery.bat`，输入画廊 ID 和代理地址。

### 方法 4：离线分析（无需代理）

如果已经保存了 HTML 文件：

```bash
python analyze_gallery_html.py debug/nhentai_gallery_658455.html
```

## 验证修复

### 测试步骤

1. **运行单元测试**：
   ```bash
   python test_gallery_parse.py
   ```
   预期：所有测试通过 ✓

2. **下载测试画廊**：
   ```bash
   python nhentai_dl.py download 658455 --debug --proxy http://127.0.0.1:7890
   ```

3. **检查日志**：
   应该看到：
   ```
   ✓ 从 JSON 提取: gallery_id=658455, media_id=XXXXXXX
   ```

4. **验证内容**：
   - 打开下载的文件夹
   - 对比第一页图片和网站上的第一页
   - 确认内容一致

### 预期结果

- ✓ JSON 数据正确提取
- ✓ media_id 不等于 gallery_id（正常情况）
- ✓ 生成的图片 URL 格式正确
- ✓ 下载的内容与网站一致

## 技术细节

### JSON 数据结构

```javascript
window._gallery = JSON.parse("{
  \"id\": 658455,              // Gallery ID (URL中的)
  \"media_id\": 2345678,        // Media ID (图片URL中的) ← 关键！
  \"title\": {
    \"english\": \"Title\",
    \"japanese\": \"タイトル\"
  },
  \"images\": {
    \"pages\": [
      {\"t\": \"j\", \"w\": 1200, \"h\": 1600},  // t: 图片类型
      {\"t\": \"p\", \"w\": 1200, \"h\": 1600},
      ...
    ]
  },
  \"tags\": [...]
}");
```

### 图片 URL 构造

```python
# 错误方式（会导致下载错误内容）
url = f"https://i.nhentai.net/galleries/{gallery.id}/1.jpg"
# 如果 id=658455，但实际 media_id=2345678，就会下载错误内容

# 正确方式
url = f"https://i.nhentai.net/galleries/{gallery.media_id}/1.jpg"
# 使用从 JSON 中提取的 media_id
```

### 图片类型映射

```python
def type_to_ext(t: str) -> str:
    return {
        'j': 'jpg',
        'p': 'png',
        'g': 'gif',
        'w': 'webp'
    }.get(t, 'jpg')
```

## 相关文件

### 修改的文件
- `nhentai_dl.py`
  - `load_gallery()` 方法：增强 JSON 提取
  - `NHentaiDownloader.__init__()` 添加 debug 参数
  - `download_gallery()` 传递 save_html 参数
  - `cmd_download()` 处理 --debug 选项

### 新增的文件
- `analyze_gallery_html.py` - HTML 分析工具
- `test_gallery_parse.py` - 单元测试
- `quick_check_gallery.bat` - 快速检查工具
- `FIX_WRONG_CONTENT.md` - 本文档

### 更新的文档
- `CHANGELOG_NHENTAI.md` - 添加 v1.3 更新日志
- `NHENTAI_README.md` - 添加故障排查部分

## 常见问题

### Q: 如何确认 media_id 提取成功？

查看下载日志中的这一行：
```
✓ 从 JSON 提取: gallery_id=658455, media_id=2345678
```

如果看到这一行，说明提取成功。

### Q: 如果看不到这一行怎么办？

可能是：
1. JSON 提取失败 - 使用 `--debug` 保存 HTML 检查
2. 使用了 HTML 备用方案 - 会显示"使用 HTML 备用解析方案"
3. 代理问题 - 检查代理设置

### Q: HTML 备用方案安全吗？

HTML 备用方案无法获取 media_id，会尝试探测：
- 尝试 gallery_id ± 0/1/2 作为 media_id
- 通过测试图片 URL 是否存在来确认

不如 JSON 提取准确，建议解决 JSON 提取失败的原因。

### Q: 如何报告问题？

提供以下信息：
1. 画廊 ID
2. 使用的命令
3. 完整的日志输出
4. `debug/` 目录下保存的 HTML 文件（如果有）

## 总结

此次修复解决了下载内容不匹配的核心问题，通过：
- ✓ 增强 JSON 提取的可靠性（4种模式）
- ✓ 添加详细日志帮助诊断问题
- ✓ 提供调试工具用于故障排查
- ✓ 创建测试用例确保正确性

用户现在应该能够正确下载画廊内容。如果仍然有问题，可以使用调试工具分析具体原因。
