# 修复完成：nhentai 下载内容不匹配问题

## 问题

用户报告下载 https://nhentai.net/g/658455/ 时，实际下载的漫画内容与网站上不一致。

## 根本原因

nhentai.net 的 **Gallery ID**（URL中的ID）和 **Media ID**（图片URL中使用的ID）是两个不同的值：

```
画廊URL:  https://nhentai.net/g/658455/           (gallery_id = 658455)
图片URL:  https://i.nhentai.net/galleries/2345678/1.jpg  (media_id = 2345678)
```

当 JSON 数据提取失败时，程序可能错误地使用 gallery_id 作为 media_id，导致下载了错误的内容。

## 修复内容

### 1. 增强 JSON 提取逻辑 ✅

**文件**: `nhentai_dl.py` - `load_gallery()` 方法

**改进**:
- 支持 4 种不同的正则表达式模式
- 按优先级依次尝试
- 添加详细日志输出
- 添加 `save_html` 参数用于调试

```python
patterns = [
    r'window\._gallery\s*=\s*JSON\.parse\("(.+?)"\);',
    r'window\._gallery\s*=\s*JSON\.parse\(\'(.+?)\'\);',
    r'JSON\.parse\("(.+?)"\)',
    r'JSON\.parse\(\'(.+?)\'\)',
]
```

### 2. 添加 debug 模式 ✅

**命令行**:
```bash
python nhentai_dl.py download 658455 --debug --proxy http://127.0.0.1:7890
```

**GUI**: 新增"调试模式(保存HTML)"复选框

**功能**: 保存 HTML 文件到 `debug/` 目录用于离线分析

### 3. 增强日志输出 ✅

现在会显示：
```
正在加载画廊信息: 658455
  使用模式匹配到 JSON 数据
  ✓ 从 JSON 提取: gallery_id=658455, media_id=2345678
标题: Example Gallery
页数: 27
```

清楚显示提取的 gallery_id 和 media_id

### 4. 创建分析工具 ✅

**新文件**: `analyze_gallery_html.py`

**用途**: 离线分析画廊页面
```bash
python analyze_gallery_html.py gallery_658455.html
```

**输出**:
- 提取的 gallery_id 和 media_id
- 生成的图片 URL 示例
- 完整 JSON 数据（保存为 .json）

### 5. 创建测试脚本 ✅

**test_gallery_parse.py** - 单元测试
- JSON 提取模式测试
- URL 生成测试
- gallery_id ≠ media_id 场景测试

**test_fix_verification.py** - 综合验证测试
- 6 个测试用例
- 覆盖所有关键功能
- 全部通过 ✓

### 6. 更新 GUI ✅

**文件**: `unified_gui.py`

**改进**:
- 添加"调试模式(保存HTML)"复选框
- 将 debug 参数传递给 NHentaiDownloader
- 完成时提示调试文件位置

### 7. 创建快速检查工具 ✅

**文件**: `quick_check_gallery.bat`

双击运行，输入画廊 ID 和代理，快速检查数据提取是否正确。

## 测试验证

### 单元测试
```bash
python test_gallery_parse.py
```
✓ JSON 提取模式测试通过
✓ 数据解析测试通过
✓ URL 生成测试通过

### 综合验证
```bash
python test_fix_verification.py
```
✓ 6/6 测试通过

## 使用指南

### 普通用户

**命令行**:
```bash
# 直接下载
python nhentai_dl.py download 658455 --proxy http://127.0.0.1:7890

# 带调试信息
python nhentai_dl.py download 658455 --debug --proxy http://127.0.0.1:7890
```

**GUI**:
1. 打开 `start_unified_gui.bat`
2. 切换到"nhentai.net"标签页
3. 勾选"调试模式(保存HTML)"（如果需要排查问题）
4. 输入画廊 ID 和代理
5. 点击"下载"

### 开发者/调试

**分析 HTML**:
```bash
# 1. 浏览器中另存为 HTML
# 2. 运行分析工具
python analyze_gallery_html.py gallery_658455.html
```

**运行测试**:
```bash
python test_gallery_parse.py
python test_fix_verification.py
```

## 文件清单

### 修改的文件
- ✅ `nhentai_dl.py` - 核心修复
- ✅ `unified_gui.py` - GUI 支持 debug 模式
- ✅ `CHANGELOG_NHENTAI.md` - 更新日志
- ✅ `NHENTAI_README.md` - 添加故障排查

### 新增的文件
- ✅ `analyze_gallery_html.py` - HTML 分析工具
- ✅ `test_gallery_parse.py` - 单元测试
- ✅ `test_fix_verification.py` - 综合验证
- ✅ `quick_check_gallery.bat` - 快速检查工具
- ✅ `FIX_WRONG_CONTENT.md` - 详细修复说明
- ✅ `FIXED_SUMMARY.md` - 本文档

## 技术要点

### Gallery ID vs Media ID

```python
# 错误：使用 gallery_id
url = f"https://i.nhentai.net/galleries/{gallery.id}/1.jpg"

# 正确：使用 media_id
url = f"https://i.nhentai.net/galleries/{gallery.media_id}/1.jpg"
```

### JSON 数据结构

```json
{
  "id": 658455,           // Gallery ID (URL)
  "media_id": 2345678,    // Media ID (图片URL) ← 关键！
  "title": {...},
  "images": {
    "pages": [
      {"t": "j", "w": 1200, "h": 1600},  // t: 图片类型
      ...
    ]
  }
}
```

### 图片类型映射

```python
't' 值:  'j' | 'p' | 'g' | 'w'
对应:   jpg | png | gif | webp
```

## 验证清单

- ✅ JSON 提取支持多种格式
- ✅ 正确区分 gallery_id 和 media_id
- ✅ 图片 URL 使用正确的 media_id
- ✅ 添加 debug 模式保存 HTML
- ✅ 日志显示提取的 ID
- ✅ GUI 支持调试模式
- ✅ 创建分析工具
- ✅ 创建测试脚本
- ✅ 更新文档
- ✅ 所有测试通过

## 预期效果

修复后：
1. ✅ 下载的内容与网站一致
2. ✅ 日志清楚显示 gallery_id 和 media_id
3. ✅ 可以保存 HTML 用于故障排查
4. ✅ 提供多种调试工具

## 如何确认修复成功

1. **查看日志**：应该看到
   ```
   ✓ 从 JSON 提取: gallery_id=658455, media_id=XXXXXXX
   ```

2. **对比内容**：下载的第一页与网站第一页一致

3. **检查 URL**：日志中的图片 URL 应包含正确的 media_id

## 后续建议

如果用户再次报告类似问题：

1. **启用 debug 模式**获取 HTML
2. **使用分析工具**检查 JSON 提取
3. **查看日志**确认 media_id 是否正确
4. **对比网站**确认页数和内容

## 相关链接

- 详细修复说明: `FIX_WRONG_CONTENT.md`
- 更新日志: `CHANGELOG_NHENTAI.md`
- 用户文档: `NHENTAI_README.md`

---

**修复完成时间**: 2026-09-22

**状态**: ✅ 已修复并验证

**测试结果**: 6/6 通过
