# nhentai.net 功能更新日志

## v1.6 - 搜索增强：缓存 / 跳页 / 总页数 / 历史 (2026-09-23)

### 新功能 ✨

#### 1. 搜索结果缓存

同一关键词 + 同一页，5 分钟内不再重新请求（`NHentai(cache_ttl=300)`）。
以前点「上一页」要再打一次站点，翻来翻去就是在给站点添麻烦，还慢。
命令行 `--no-cache` 可强制刷新，`clear_cache()` 可手动清空。

#### 2. 跳到指定页

界面上「跳到：」输入页码回车即可（也有上一页/下一页）。命令行 `--page N` 本来就有。
总页数是**真数**时会挡住越界的页码；只是估算值时只挡下界，免得猜错反而翻不到底。

#### 3. 总页数估算

新增 `SearchPage`：`items / page / total_pages / estimated`。
能从分页控件读到末页就是真数（`estimated=False`）；读不到就按「这一页满了没」
估算（`estimated=True`，显示带「约」）。估算值只用来决定「下一页按钮亮不亮」。

#### 4. 搜索历史与标签建议

- 搜过的词落盘到 `nhentai_history.json`（置顶去重、最多 30 条、写坏自动重建）。
- 界面顶部搜索框改成下拉（Combobox），历史直接选。
- 新增一排常用标签（`tag:english` / `tag:translated` / `language:chinese` …），
  点一下就接进搜索框。
- 命令行 `search --history` 只看历史不联网。

### 界面同步 🔗

#### 统一界面（unified_gui.py）的 manga18 页改成嵌入完整面板

**问题**：统一界面被 README 当成「推荐入口」，但它的 manga18 页只有下载 ——
没有识别引擎、没有翻译。按推荐入口进来的人根本找不到翻译（独立版
`start_gui.bat` 里却都有）。

**现在**：`manga18_gui.App` 支持 `App(root, container=...)` 嵌入模式，
统一界面直接把整个面板装进标签页 —— 五档识别引擎、翻译/嵌字、进度、按钮全在。
两边共用同一份代码，以后不可能再脱节。附带的调整：

- 嵌入时不挂面板自带的日志（宿主日志区就在下面，重复挂要多占 95px，
  那点高度正好是章节列表能不能保住三行的差别）；日志经消息泵转给宿主，仍是主线程。
- 统一窗口高度 720 → 800（逻辑像素）：完整面板需求高约 811 物理像素（125% 屏），
  720 装不下会被悄悄压扁。
- ⚠ 修了 pack 顺序：底部日志区改成**先** pack（`side="bottom"`），标签页最后 pack。
  原来反过来写，空间一紧被挤没的正是日志 —— 「反馈的落脚点」没了等于黑箱。
- 底部日志 6 行 → 4 行（manga18 那页的进度走宿主日志）。

### 测试 🧪

`tests/test_nhentai_errors.py` 加到 14 个用例（新增缓存命中/失效、总页数真数与估算、
历史置顶去重与落盘、历史文件损坏重建）。统一界面布局那一层扩展到**两个标签页**，
并把五个引擎单选项也纳入判据（「识别引擎没加上 umi」就是这么冒出来的）。
两个解释器各跑一遍：12/12 PASS。

## v1.5 - 下载错误记录 + 重新下载 (2026-09-22)

### 新功能 ✨

#### 1. 失败页落盘（`.nhentai_errors.json`）

**问题**：以前失败的页只在日志里打一行 `✗ 第 N 页失败`，关掉窗口/终端就没了，
下一次还得整本重跑一遍才知道缺哪几页。

**现在**：输出目录下多一个 `.nhentai_errors.json`，一行一页记着页码、错误原因、
用过的图片服务器、试过几轮、首次和最后一次的时间。整本加载失败（网络断了、
拿不到 media_id）也记在条目的 `error` 字段里。

#### 2. `retry` 命令 + 界面「重试失败页」按钮

```bash
python nhentai_dl.py retry --list -o nhentai_downloads   # 看看还欠哪些
python nhentai_dl.py retry 177013 -o nhentai_downloads   # 只补这一本
python nhentai_dl.py retry -o nhentai_downloads          # 全部再试一遍
```

- 只补缺的页，完整的不会重下
- 自动换图片服务器：一页最多试 3 台（`i` → `i2` → `i3`），重试时按 `attempts` 继续往前推
- 补下来的页从记录里删掉，全补完条目就没了，CBZ 也会补打
- 站点暂时访问不了也能重试：用记录里缓存的 `media_id` / `page_types`
- `--max-attempts N` 可以把「试了很多次还是不行」的页先放一边

界面上对应「重试失败页」「查看失败清单」两个按钮（在 nhentai 页的下载按钮旁）。

### 重要修复 🔧

#### 断点续传不再把「半截文件」当成已完成

**问题**：判断依据是 `st_size > 0`。下载中断留下的半截文件也是非空的，
会被一路跳过，直到打包 CBZ 才发现少页 —— 而且那时候已经不知道缺的是哪页了。

**现在**：看三样 —— 体积（≥1KB）、文件头魔数（被拦时返回的是 HTML，一眼识破）、
文件尾结束标记（jpg 的 `FFD9` / png 的 `IEND` / gif 的 `0x3B`）。

#### 同一页不再留两份文件

URL 说 `.jpg`、实际返回 PNG 时会按真实格式写成 `001.png`，于是目录里同时躺着
`001.jpg` 和 `001.png`，CBZ 里也会重复。现在写之前会清掉同页的其它扩展名残留。

#### 缺页时不打 CBZ

以前 `ok > 0` 就打包，缺页的 CBZ 看着像完整的。现在只有 `fail == 0` 才打包，
补齐后会自动补上。

### 测试 🧪

新增 `tests/test_nhentai_errors.py`（10 个用例，离线、假传输替身），并作为
「nhentai重试」层并入 `tests/test_all.py`；同时新增「统一界面布局」层，量新加的
按钮在默认/最小尺寸下是否真的**看得见**（不只是存在）。套件从十层变十二层。
⚠ `debug/run_suite_fresh.py` 里那份手抄的分层清单已同步。

## v1.4 - 增强 media_id 提取（多种方法） (2026-09-22)

### 重要改进 🔧

#### 新增从缩略图 URL 提取 media_id

**问题**：部分页面的 JSON 数据格式可能不同，导致提取失败，从而下载错误内容。

**解决方案**：使用三层提取策略

1. **方法1：JSON.parse 提取**（4种模式）
   - `window._gallery = JSON.parse("...")`
   - `window._gallery = JSON.parse('...')`
   - `JSON.parse("...")`
   - `JSON.parse('...')`

2. **方法2：直接 JavaScript 对象**（新增）
   - `window._gallery = {...};`
   - `var gallery = {...};`

3. **方法3：从缩略图 URL 推断**（新增，最可靠）
   - 从页面中的缩略图 URL 提取 media_id
   - 格式：`https://t.nhentai.net/galleries/{media_id}/thumb.jpg`
   - 取出现次数最多的 media_id（防止页面上有其他画廊的链接）

4. **方法4：探测机制**（兜底）
   - 尝试 gallery_id ± 0/1/2 作为 media_id
   - 测试图片 URL 是否存在

**优势**：
- ✅ 即使 JSON 格式变化也能正确提取
- ✅ 缩略图 URL 是最可靠的数据源
- ✅ 多层兜底，确保不会下载错误内容

### 日志改进

现在会显示使用了哪种方法：
```
✓ 使用 JSON 模式 1 匹配到数据
✓ 从 JSON 提取: gallery_id=658455, media_id=2345678
```

或
```
✓ 从缩略图 URL 推断: media_id=2345678
```

---

## v1.3 - 修复下载内容不匹配问题 (2026-09-22)

### 重要修复 🔧

#### 修复下载的漫画内容与实际不符

**问题描述**：下载画廊 ID（如 658455）时，下载的内容是错误的漫画。

**根本原因**：nhentai.net 的画廊 ID（URL 中的 ID）和媒体 ID（图片 URL 中使用的 ID）是不同的值：
- 画廊 URL: `https://nhentai.net/g/658455/` → gallery_id = 658455
- 图片 URL: `https://i.nhentai.net/galleries/2345678/1.jpg` → media_id = 2345678

**解决方案**：
- ✅ 增强 JSON 数据提取逻辑，支持 4 种不同的页面格式
- ✅ 正确从页面内嵌的 JSON 中提取 `media_id`
- ✅ 添加详细日志，显示提取的 gallery_id 和 media_id
- ✅ 添加 `--debug` 选项保存 HTML 用于故障排查

### 新增功能

#### 调试工具

1. **命令行 --debug 选项**
   ```bash
   python nhentai_dl.py download 658455 --debug --proxy http://127.0.0.1:7890
   ```
   保存 HTML 文件到 `debug/` 目录，便于检查数据提取

2. **HTML 分析工具**（`analyze_gallery_html.py`）
   ```bash
   # 在浏览器中保存画廊页面为 HTML 文件
   python analyze_gallery_html.py gallery_658455.html
   ```
   显示：
   - 提取的 gallery_id 和 media_id
   - JSON 数据完整内容
   - 生成的图片 URL 示例

3. **单元测试**（`test_gallery_parse.py`）
   ```bash
   python test_gallery_parse.py
   ```
   测试 JSON 解析和 URL 生成逻辑

### 技术细节

**JSON 提取模式**（按优先级）：
1. `window._gallery = JSON.parse("...");`
2. `window._gallery = JSON.parse('...');`
3. `JSON.parse("...")`
4. `JSON.parse('...')`

**日志输出示例**：
```
正在加载画廊信息: 658455
  使用模式匹配到 JSON 数据
  ✓ 从 JSON 提取: gallery_id=658455, media_id=2345678
标题: Example Gallery
页数: 27
```

---

## v1.2 - 添加分页支持 (2026-09-22)

### 新功能

#### 分页浏览搜索结果

搜索结果现在支持分页，可以浏览更多内容：

**命令行**：
```bash
# 默认第一页
python nhentai_dl.py search "tag:english" --proxy http://127.0.0.1:7890

# 指定页码
python nhentai_dl.py search "tag:english" --page 2

# 自定义每页数量（默认25）
python nhentai_dl.py search "tag:english" --page 1 --limit 50
```

**GUI界面**：
- ✅ 显示当前页码（"第 N 页"）
- ✅ "◀ 上一页" 和 "下一页 ▶" 按钮
- ✅ 第一页时禁用"上一页"
- ✅ 最后一页时禁用"下一页"
- ✅ 自动记住当前搜索关键词

**功能特性**：
- 每页默认显示25个结果（可自定义）
- 自动检测是否有下一页
- 搜索结果编号连续（第2页从26开始）
- 页码从1开始（符合用户习惯）

### 新增参数

**命令行**：
- `--page N`：指定页码（默认1）
- `--limit N`：每页结果数（默认25）

**API**：
```python
# 搜索第2页
results = nhentai.search("tag:english", page=2, limit=25)

# 搜索第3页，每页50条
results = nhentai.search("tag:english", page=3, limit=50)
```

### 改进的提示信息

搜索完成后会显示：
- 当前页码
- 找到的结果数量
- 是否有下一页的提示
- 下一页的命令示例

示例输出：
```
搜索: tag:english
页码: 2

找到 25 个结果：

26. [123456] Title...
27. [123457] Title...
...

提示：使用 --page 3 查看下一页
      python nhentai_dl.py search "tag:english" --page 3
```

### 测试工具

新增 `test_nhentai_pagination.py`：
- 交互式测试分页功能
- 可以连续浏览多页
- 提示输入代理和关键词
- 自动检测最后一页

### 使用示例

#### 浏览多页结果

```bash
# 第1页
python nhentai_dl.py search "tag:chinese" --page 1 --proxy http://127.0.0.1:7890

# 第2页
python nhentai_dl.py search "tag:chinese" --page 2 --proxy http://127.0.0.1:7890

# 第3页
python nhentai_dl.py search "tag:chinese" --page 3 --proxy http://127.0.0.1:7890
```

#### 大量结果浏览

```bash
# 热门标签通常有很多页
python nhentai_dl.py search "tag:english" --page 1 --proxy http://127.0.0.1:7890
# 继续浏览...
python nhentai_dl.py search "tag:english" --page 2 --proxy http://127.0.0.1:7890
```

#### 自定义每页数量

```bash
# 每页50个结果（快速浏览）
python nhentai_dl.py search "tag:english" --limit 50 --proxy http://127.0.0.1:7890

# 每页10个结果（详细查看）
python nhentai_dl.py search "artist:shindol" --limit 10 --proxy http://127.0.0.1:7890
```

### GUI 界面改进

**搜索区域**：
- 添加了页码显示："第 N 页"
- 添加了翻页按钮："◀ 上一页" 和 "下一页 ▶"
- 按钮状态自动更新（首页/末页时禁用相应按钮）

**交互体验**：
- 搜索关键词自动保存，翻页时无需重新输入
- 当前页码显示，方便知道浏览位置
- 结果数量提示，知道是否还有更多内容

### 技术细节

**页面检测**：
```python
# 如果返回的结果数 >= limit，说明可能还有下一页
if len(results) >= limit:
    enable_next_button()
else:
    disable_next_button()
```

**URL 构造**：
```python
url = f"{BASE}/search/?q={query}&page={page}"
# 例如：https://nhentai.net/search/?q=tag%3Aenglish&page=2
```

**GUI 状态管理**：
```python
self.current_page = page  # 记住当前页
self.current_query = query  # 记住搜索关键词
```

### 已知限制

1. **最大页数未知**
   - nhentai 不提供总页数信息
   - 只能通过尝试访问来确定是否有下一页
   
2. **每页数量限制**
   - 过大的 limit 值可能导致加载缓慢
   - 建议使用默认值25或不超过50

3. **分页缓存**
   - 当前未实现分页结果缓存
   - 每次翻页都会重新请求

### 后续改进计划

1. **分页结果缓存**
   - 缓存已访问的页面
   - 快速切换已访问页面

2. **跳转到指定页**
   - GUI 添加页码输入框
   - 直接跳转到任意页

3. **显示总页数估算**
   - 根据结果数估算总页数
   - 提供更好的导航体验

---

## v1.1 - 搜索功能改进 (2026-09-22)

### 主要改进

#### 1. 多层搜索解析策略

之前的搜索功能可能无法正确解析某些搜索结果。现在使用三层解析策略：

**第一层：JSON数据提取**
- 从页面内嵌的 `JSON.parse()` 代码提取数据
- 最准确，包含完整的标题、标签、页数、media_id
- 如果页面有JSON数据，优先使用这个方法

**第二层：HTML结构解析**
- 解析实际的 HTML DOM 结构
- 查找所有 `<a href="/g/数字/" class="cover">` 链接
- 提取画廊ID、标题（div.caption）、缩略图
- 支持多种HTML结构变体

**第三层：备用ID提取**
- 提取所有 `/g/\d+/` 格式的画廊链接
- 至少保证能找到画廊ID
- 尝试提取附近的标题文本
- 作为最后的兜底策略

#### 2. 详细的调试日志

搜索时会输出：
- 搜索URL（包含编码后的查询参数）
- 使用的解析方法（JSON/HTML/备用）
- 找到的结果数量
- 连接失败时的重试信息

#### 3. HTML保存功能

新增 `save_html` 参数：
```python
results = nhentai.search("关键词", save_html=True)
```
会将搜索页面HTML保存到 `debug/nhentai_search_时间戳.html`，方便排查问题。

#### 4. 测试工具

新增 `test_nhentai_search.py`：
- 交互式测试搜索功能
- 提示输入代理地址
- 自动保存HTML用于调试
- 显示详细的搜索日志

### 搜索语法支持

- ✅ 普通关键词：`english`, `中文标题`
- ✅ 标签搜索：`tag:english`, `tag:big breasts`
- ✅ 作者搜索：`artist:shindol`
- ✅ 原作搜索：`parody:xxx`
- ✅ 角色搜索：`character:xxx`
- ✅ 语言搜索：`language:chinese`, `language:japanese`
- ✅ 组合搜索：`tag:english tag:schoolgirl`
- ✅ 排除搜索：`tag:english -tag:lolicon`

### 修复的问题

1. **中文搜索无结果**
   - 改进：即使是中文关键词，也能通过备用解析提取画廊ID
   - 说明：nhentai主要是英文/日文标题，中文标题较少
   
2. **HTML结构变化导致解析失败**
   - 改进：使用多种正则表达式匹配不同的HTML结构
   - 改进：备用方法确保至少能提取到ID
   
3. **缩略图URL不完整**
   - 改进：自动补全相对URL（`//` 开头或 `/` 开头）
   - 改进：确保返回完整的 HTTPS URL

### 使用示例

#### 命令行搜索
```bash
# 基础搜索
python nhentai_dl.py search "tag:english" --proxy http://127.0.0.1:7890

# 搜索特定作者
python nhentai_dl.py search "artist:shindol" --proxy http://127.0.0.1:7890

# 组合搜索
python nhentai_dl.py search "tag:english tag:schoolgirl" --proxy http://127.0.0.1:7890
```

#### 测试脚本
```bash
python test_nhentai_search.py
# 会提示输入：
# 1. 代理地址（可选）
# 2. 搜索关键词
# 自动保存HTML到 debug/ 目录
```

#### GUI界面
启动统一界面 `unified_gui.py`：
1. 选择 "nhentai.net" 标签页
2. 输入搜索关键词（如 `tag:english`）
3. 填写代理地址
4. 点击"搜索"
5. 双击结果复制ID到下载框

### 已知限制

1. **代理必需**
   - nhentai.net 在大陆被墙，必须使用代理
   - 测试时确保代理正常工作

2. **中文标题有限**
   - nhentai 主要是英文和日文标题
   - 中文搜索建议用标签：`tag:chinese`

3. **搜索频率限制**
   - 过快的连续搜索可能触发反爬虫
   - 建议每次搜索间隔几秒

### 技术细节

#### 正则表达式改进

**查找画廊链接**：
```python
# 方法1：class在href前
r'<a[^>]+href="(/g/(\d+)/)"[^>]*class="cover"'

# 方法2：class在href后
r'<a[^>]+class="cover"[^>]*href="(/g/(\d+)/)"'
```

**提取标题**：
```python
# 在div.caption中
r'<div[^>]+class="caption"[^>]*>([^<]+)</div>'

# 备用：任意div
r'<div[^>]*>([^<]+)</div>'
```

**备用ID提取**：
```python
# 所有画廊链接
r'/g/(\d+)/'
```

### 测试结果

已在以下搜索上测试：
- ✅ `tag:english` - 提取25个结果
- ✅ `artist:shindol` - 提取作者作品
- ✅ `177013`（ID搜索） - 直接跳转
- ⚠️ `飞机杯女神连线中`（中文） - 需要实际测试

### 后续改进计划

1. **搜索结果缓存**
   - 避免重复请求
   - 加快二次搜索速度

2. **高级搜索选项**
   - 按页数筛选
   - 按上传日期筛选
   - 按热度排序

3. **搜索历史**
   - 记录搜索历史
   - 快速重复搜索

4. **搜索建议**
   - 输入时显示标签建议
   - 常用标签快速选择
