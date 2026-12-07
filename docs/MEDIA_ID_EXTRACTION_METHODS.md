# nhentai media_id 提取方法说明

## 问题背景

nhentai.net 使用两个不同的 ID：
- **Gallery ID**：显示在 URL 中（如 `https://nhentai.net/g/658455/` 中的 658455）
- **Media ID**：用于构造图片 URL（如 `https://i.nhentai.net/galleries/2345678/1.jpg` 中的 2345678）

**这两个 ID 通常不相同！** 如果使用错误的 ID，会下载到其他画廊的内容。

## 提取策略（四层兜底）

### 方法 1：JSON.parse 提取（最准确）

从页面中内嵌的 JavaScript 代码提取 JSON 数据。

**支持的格式**：
```javascript
// 格式 1
window._gallery = JSON.parse("{\"id\":658455,\"media_id\":2345678,...}");

// 格式 2
window._gallery = JSON.parse('{"id":658455,"media_id":2345678,...}');

// 格式 3
var data = JSON.parse("{\"id\":658455,\"media_id\":2345678,...}");

// 格式 4
var data = JSON.parse('{"id":658455,"media_id":2345678,...}');
```

**优点**：
- ✅ 最准确，包含完整的画廊信息
- ✅ 获取标题、标签、页数、每页图片类型等

**缺点**：
- ❌ 依赖页面结构
- ❌ 不同版本的页面可能格式不同

---

### 方法 2：JavaScript 对象提取（应对格式变化）

直接从 JavaScript 对象中提取数据（不经过 JSON.parse）。

**支持的格式**：
```javascript
// 格式 1
window._gallery = {id: 658455, media_id: 2345678, ...};

// 格式 2
var gallery = {id: 658455, media_id: 2345678, ...};
```

**优点**：
- ✅ 应对不使用 JSON.parse 的页面
- ✅ 仍能获取完整信息

**缺点**：
- ❌ 需要清理 JavaScript 注释
- ❌ JSON 解析可能失败

---

### 方法 3：从缩略图 URL 推断（最可靠）⭐

**这是新增的关键方法！**

从页面中的缩略图 URL 直接提取 media_id。

**原理**：
nhentai 的缩略图 URL 格式固定：
```
https://t.nhentai.net/galleries/{media_id}/1t.jpg
https://i.nhentai.net/galleries/{media_id}/cover.jpg
https://i2.nhentai.net/galleries/{media_id}/thumb.jpg
```

**提取逻辑**：
1. 使用正则表达式匹配所有缩略图 URL
2. 提取其中的 media_id
3. 统计出现次数，取最多的那个（防止页面上有其他画廊的链接）

**正则表达式**：
```python
r'https?://[ti]\d*\.nhentai\.net/galleries/(\d+)/'
```

**匹配示例**：
- ✅ `https://t.nhentai.net/galleries/123456/1t.jpg` → 123456
- ✅ `https://i.nhentai.net/galleries/789012/cover.jpg` → 789012
- ✅ `https://i2.nhentai.net/galleries/345678/thumb.jpg` → 345678
- ✅ `https://i7.nhentai.net/galleries/999999/1.jpg` → 999999
- ❌ `https://nhentai.net/g/222222/` → 不匹配

**优点**：
- ✅ **最可靠**：缩略图肯定存在，URL 格式固定
- ✅ 不依赖 JavaScript 代码结构
- ✅ 即使 JSON 提取失败也能正确获取
- ✅ 通过统计出现次数避免干扰

**缺点**：
- ❌ 无法获取标题、标签等额外信息（需要从 HTML 解析）

**示例场景**：
```html
<!-- 当前画廊的缩略图（出现 5 次） -->
<img src="https://t.nhentai.net/galleries/555555/1t.jpg" />
<img src="https://t.nhentai.net/galleries/555555/2t.jpg" />
<img src="https://t.nhentai.net/galleries/555555/3t.jpg" />
<img src="https://t.nhentai.net/galleries/555555/4t.jpg" />
<img src="https://t.nhentai.net/galleries/555555/cover.jpg" />

<!-- 相关推荐（各出现 1 次） -->
<img src="https://t.nhentai.net/galleries/666666/cover.jpg" />
<img src="https://t.nhentai.net/galleries/777777/cover.jpg" />
```

**提取结果**：
```
media_id 候选: {'555555': 5, '666666': 1, '777777': 1}
最终 media_id: 555555 ✅（出现次数最多）
```

---

### 方法 4：探测机制（最后兜底）

当所有方法都失败时，尝试猜测 media_id。

**策略**：
1. 尝试 gallery_id 本身
2. 尝试 gallery_id ± 1
3. 尝试 gallery_id ± 2

对每个候选值：
- 构造测试 URL：`https://i.nhentai.net/galleries/{media_id}/1.jpg`
- 发送 HEAD 请求检查是否存在
- 如果存在，就使用这个 media_id

**优点**：
- ✅ 最后的保障，总比失败好

**缺点**：
- ❌ 可能猜错（虽然概率很低）
- ❌ 需要额外的网络请求
- ❌ 慢

---

## 执行顺序

```
开始
  ↓
方法1: JSON.parse 提取
  ↓ 失败
方法2: JavaScript 对象提取
  ↓ 失败
方法3: 从缩略图 URL 推断 ⭐
  ↓ 失败
方法4: 探测机制
  ↓ 失败
报错：无法获取 media_id
```

## 日志输出

**成功的情况**：
```
正在加载画廊信息: 658455
  ✓ 使用 JSON 模式 1 匹配到数据
  ✓ 从 JSON 提取: gallery_id=658455, media_id=2345678
标题: Example Gallery
页数: 27
```

**使用缩略图的情况**：
```
正在加载画廊信息: 658455
  ✗ 使用 JSON 模式 1~4 均未匹配
  ✗ 直接对象提取失败
  ✓ 从缩略图 URL 推断: media_id=2345678
标题: Example Gallery (从 HTML 提取)
页数: 27
```

**使用探测的情况**：
```
正在加载画廊信息: 658455
  ⚠ 所有方法都失败，使用 HTML 备用解析（需要探测 media_id）
  探测到 media_id: 2345678
标题: Example Gallery
页数: 27
```

## 测试验证

运行测试：
```bash
python test_thumbnail_extraction.py
python test_fix_verification.py
```

**测试覆盖**：
- ✅ 正则表达式匹配各种服务器（t/i/i2/i7）
- ✅ 单个画廊多个缩略图
- ✅ 混合场景（页面上有多个画廊的链接）
- ✅ 出现次数统计（取最多的）
- ✅ 综合验证：7/7 测试通过

## 为什么需要多种方法？

1. **页面格式可能变化**
   - nhentai 可能更新页面结构
   - 不同地区可能有不同版本

2. **JavaScript 可能被混淆**
   - 反爬虫措施可能改变代码格式
   - 变量名可能不同

3. **缩略图 URL 最稳定**
   - 图片服务器的 URL 格式不太可能改变
   - 这是实际的内容地址，必须保持稳定

4. **探测是最后的保障**
   - 即使所有提取都失败
   - 仍然有机会找到正确的 media_id

## 使用建议

**普通用户**：
- 无需关心细节，程序会自动选择最佳方法
- 如果下载内容不对，使用 `--debug` 查看日志
- 检查日志中的 `media_id` 是否正确

**开发者**：
- 优先确保缩略图提取逻辑正确（最可靠）
- JSON 提取可以获取更多信息，但不可完全依赖
- 保留多层兜底，确保鲁棒性

**故障排查**：
1. 使用 `--debug` 保存 HTML
2. 运行 `analyze_gallery_html.py` 查看提取结果
3. 检查日志中使用了哪种方法
4. 如果缩略图提取失败，检查页面是否有缩略图

## 技术细节

**Counter 的使用**：
```python
from collections import Counter

thumb_matches = ['555555', '555555', '555555', '666666', '777777']
media_id_candidates = Counter(thumb_matches)
# Counter({'555555': 3, '666666': 1, '777777': 1})

media_id = media_id_candidates.most_common(1)[0][0]
# '555555'
```

**正则的 [ti]\d* 部分**：
- `[ti]`：匹配 't' 或 'i'（两种服务器前缀）
- `\d*`：匹配 0 个或多个数字（i2、i7 等）
- 完整匹配：t、i、i2、i3、i5、i7

## 相关文件

- `nhentai_dl.py` - 核心实现（load_gallery 方法）
- `test_thumbnail_extraction.py` - 缩略图提取测试
- `test_fix_verification.py` - 综合验证测试
- `analyze_gallery_html.py` - HTML 分析工具
- `CHANGELOG_NHENTAI.md` - 更新日志

## 总结

通过**四层提取策略**，特别是新增的**缩略图 URL 推断方法**，现在能够：

✅ 应对各种页面格式变化
✅ 即使 JSON 提取失败也能正确获取 media_id
✅ 防止下载错误的画廊内容
✅ 提供详细的日志用于故障排查

**缩略图提取是最可靠的方法**，因为它直接从实际的图片 URL 中提取 ID，不依赖页面的 JavaScript 代码结构。
