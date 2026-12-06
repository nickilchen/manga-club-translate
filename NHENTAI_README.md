# nhentai.net 下载工具

从 nhentai.net 批量下载本子到本地，支持搜索、断点续传、CBZ 打包。

## 特点

- **零依赖**：纯 Python 标准库实现，不需要 pip install 任何东西
- **搜索下载**：支持按关键词搜索和标签筛选
- **批量下载**：一次下载多个画廊
- **断点续传**：已下载的页面自动跳过
- **CBZ 打包**：可选打包成漫画阅读器通用格式（带 ComicInfo.xml）
- **多线程**：并发下载，速度快
- **代理支持**：大陆访问需要代理

## 环境要求

- Python 3.8 或更高版本
- **无需安装任何第三方包**（纯标准库）
- 大陆访问需要代理（Clash / v2rayN 等）

## 快速开始

### 1. 搜索

```bash
# 基础搜索
python nhentai_dl.py search "english"

# 按标签搜索
python nhentai_dl.py search "tag:english"

# 搜索特定作者
python nhentai_dl.py search "artist:shindol"

# 组合搜索（空格分隔）
python nhentai_dl.py search "tag:english tag:big breasts"

# 使用代理
python nhentai_dl.py search "english" --proxy http://127.0.0.1:7890

# 限制结果数量
python nhentai_dl.py search "english" --limit 50
```

### 2. 下载

```bash
# 按 ID 下载
python nhentai_dl.py download 177013

# 按 URL 下载
python nhentai_dl.py download https://nhentai.net/g/177013/

# 批量下载多个
python nhentai_dl.py download 177013 123456 789012

# 使用代理
python nhentai_dl.py download 177013 --proxy http://127.0.0.1:7890

# 指定输出目录
python nhentai_dl.py download 177013 -o D:\Downloads\nhentai

# 打包成 CBZ
python nhentai_dl.py download 177013 --cbz

# 打包后删除源图片
python nhentai_dl.py download 177013 --cbz --no-keep-images

# 调整并发数（默认 4）
python nhentai_dl.py download 177013 -j 8

# 静默模式
python nhentai_dl.py download 177013 -q
```

### 3. Windows 快捷方式

双击 **`start_nhentai.bat`** 可以快速启动，或者把它拖到桌面创建快捷方式。

## 命令详解

### 全局参数

- `--proxy <URL>`：HTTP 代理地址，如 `http://127.0.0.1:7890`
- `--cookie <string>`：Cookie 字符串（如果站点要求登录）
- `--timeout <秒>`：请求超时时间（默认 30 秒）
- `-q, --quiet`：静默模式，只输出错误

### search 命令

搜索 nhentai 画廊。

```bash
python nhentai_dl.py search <关键词> [选项]
```

**参数：**
- `<关键词>`：搜索内容，支持标签语法
- `--page N`：页码（默认 1）
- `--limit N`：限制结果数量（默认 25）
- `--no-cache`：跳过搜索结果缓存（默认 5 分钟内同一页不重复请求）
- `--history`：只列出搜索历史，不联网

**标签语法示例：**
- `tag:english` - 英文标签
- `artist:xxx` - 特定作者
- `parody:xxx` - 特定作品
- `character:xxx` - 特定角色
- `group:xxx` - 特定社团
- `language:xxx` - 特定语言

### 搜索结果缓存 / 跳页 / 总页数 / 历史

- **缓存**：同一关键词 + 同一页，5 分钟内不再重新请求 —— 翻回上一页是瞬间的。
  想强制刷新：命令行加 `--no-cache`。
- **跳页**：命令行 `--page N`；界面里在「跳到：」里填页码按回车，或点上一页/下一页。
- **总页数**：输出里的 `第 3 / 约 12 页`。能从分页控件读到就是**真数**，读不到时只能按
  「这一页有没有满」**估算**（显示带「约」）—— 估算值只用来决定「下一页按钮亮不亮」，
  别当精确值。
- **历史**：搜过的词记在 `nhentai_history.json`。界面顶部的搜索框下拉就能选；
  命令行 `search --history` 列出来。文件写坏了会自动当「没有历史」，不会带崩界面。
- **常用标签**：界面里有一排常用语法（`tag:english`、`tag:translated`…），
  选一个就接进搜索框，不用手敲。

### download 命令

下载画廊到本地。

```bash
python nhentai_dl.py download <ID或URL...> [选项]
```

**参数：**
- `<ID或URL...>`：一个或多个画廊 ID 或完整 URL
- `-o, --out-dir <目录>`：输出目录（默认 `nhentai_downloads`）
- `-j, --jobs N`：并发下载数（默认 4）
- `--cbz`：下载后打包成 CBZ 格式
- `--no-keep-images`：打包 CBZ 后删除源图片文件

### retry 命令

重新下载**之前失败的页**（不是重下整本）。

```bash
python nhentai_dl.py retry [ID或URL...] [选项]
```

**参数：**
- `<ID或URL...>`：画廊 ID 或 URL；**留空 = 把记录里所有失败的都补一遍**
- `-o, --out-dir <目录>`：输出目录（**要和下载时用的是同一个**，默认 `nhentai_downloads`）
- `--list`：只打印失败清单，不联网
- `--max-attempts N`：试过 N 次以上的页先跳过（0 = 不限，默认 0）
- `-j / --cbz / --no-keep-images / --debug`：同 download

```bash
# 看看还欠哪些页
python nhentai_dl.py retry --list -o nhentai_downloads

# 只补 177013
python nhentai_dl.py retry 177013 -o nhentai_downloads

# 把所有失败记录都再试一遍（会自动换一台图片服务器）
python nhentai_dl.py retry -o nhentai_downloads --proxy http://127.0.0.1:7890
```

## 失败记录与重新下载

失败的页会写进 **输出目录/.nhentai_errors.json**，一行一页，记着：

| 字段 | 说明 |
|------|------|
| `page` | 页码 |
| `error` | 最后一次的失败原因（404 / 超时 / 返回的是 HTML…） |
| `attempts` | 含首次在内共试过几轮 |
| `server` | 这一轮从哪台图片服务器开始（`i`/`i2`/`i3`/`i5`/`i7` 轮换） |
| `url` | 最后一次尝试的地址，方便手工核对 |
| `first_time` / `last_time` | 首次失败 / 最后一次尝试的时间 |

几个行为要点：

- **只补缺的页**：已有且完整的文件不会重下。
- **自动换服务器**：一页最多试 3 台（`i` → `i2` → `i3`）。某台 CDN 偶尔只挂掉几张图，
  换一台通常就好了；重试时还会按 `attempts` 继续往前推。
- **修好就清掉**：补下来的页会从记录里删掉，全补完条目就没了，CBZ 也会补打。
- **整本加载失败也算失败**：记在 `error` 字段里，重试时整本重来。
- **站点暂时访问不了也能重试**：会用记录里缓存的 `media_id` 和 `page_types`。
- **缺页时不打 CBZ**：缺页的 CBZ 看着像完整的，补齐后重跑会自动打包。

## 下载结果

```
nhentai_downloads/
└── [177013] Metamorphosis/
    ├── 001.jpg
    ├── 002.jpg
    ├── ...
    └── 225.jpg
```

如果使用了 `--cbz` 选项：

```
nhentai_downloads/
├── [177013] Metamorphosis/
│   └── (图片文件)
└── [177013] Metamorphosis.cbz   ← 可直接用阅读器打开
```

CBZ 文件包含：
- 所有页面图片
- ComicInfo.xml（元数据，支持漫画管理软件）

## nhentai 站点说明

### URL 结构

- **画廊页面**：`https://nhentai.net/g/{id}/`
- **搜索页面**：`https://nhentai.net/search/?q={query}`
- **图片 CDN**：`https://i.nhentai.net/galleries/{media_id}/{page}.{ext}`

### 图片类型代码

nhentai 使用单字母代码表示图片格式：
- `j` = JPG
- `p` = PNG  
- `g` = GIF
- `w` = WebP

### 标签系统

nhentai 使用标签来组织内容：
- **Tag**：通用标签
- **Artist**：作者
- **Parody**：原作
- **Character**：角色
- **Group**：社团
- **Language**：语言
- **Category**：分类

## 常见问题

### Q: 提示"连接失败"或"HTTP 403"？

A: 大陆直连 nhentai.net 通常被阻断，需要使用代理：

```bash
python nhentai_dl.py download 123456 --proxy http://127.0.0.1:7890
```

代理地址根据你的代理软件设置（Clash 默认 7890 端口，v2rayN 默认 10809）。

### Q: 搜索返回空结果？

A: 可能原因：
1. 未使用代理（大陆访问受限）
2. 关键词拼写错误
3. 标签不存在

尝试：
- 加上 `--proxy` 参数
- 使用更通用的关键词
- 直接用 ID 下载

### Q: 下载到一半中断了怎么办？

A: 直接重新运行相同的下载命令，已下载的文件会自动跳过，从断点继续。

判断「这页算不算下好了」看三样：体积、文件头魔数、文件尾结束标记。
**下了一半的文件也是非空的**，只看大小会被当成已完成一直跳过去 —— 现在不会了。
如果担心这个判断太严，可以在构造下载器时传 `verify_existing=False` 退回旧行为。

### Q: 某些图片下载失败？

A: 可能原因：
1. 服务器临时故障 —— 换台 CDN 通常就好
2. 图片被删除 —— 站点问题，无法解决
3. 网络不稳定 / 被拦 —— 检查代理连接（返回的是 HTML 而非图片时会明确报出来）

失败页会记进 `输出目录/.nhentai_errors.json`，一页最多自动换 3 台图片服务器
（`i` / `i2` / `i3`）。还没下来的：

```bash
python nhentai_dl.py retry --list -o nhentai_downloads   # 看看欠哪些
python nhentai_dl.py retry -o nhentai_downloads           # 全部再试一遍
```

图形界面里对应的是「重试失败页」和「查看失败清单」两个按钮。

### Q: 如何查看某个画廊的 ID？

A: 打开画廊页面，URL 中 `/g/` 后面的数字就是 ID。

例如：`https://nhentai.net/g/177013/` → ID 是 `177013`

例如：`https://nhentai.net/g/177013/` → ID 是 `177013`

### Q: CBZ 文件用什么软件打开？

A: 常见漫画阅读器都支持：
- **Windows**: CDisplayEx, YACReader, ComicRack, Sumatra PDF
- **macOS**: Simple Comic, YACReader
- **Android**: Tachiyomi, Perfect Viewer, Moon+ Reader
- **iOS**: YACReader, Chunky Comic Reader

### Q: 某些图片下载失败？

A: 可能原因：
1. 服务器临时故障 - 稍后重试
2. 图片被删除 - 站点问题，无法解决
3. 网络不稳定 - 检查代理连接

程序会自动重试失败的下载，如果多次失败会在日志中标记。

### Q: 下载的漫画内容和实际不一样？

A: 这通常是因为 JSON 数据提取失败导致使用了错误的 `media_id`。

**原因说明**：
- nhentai 的画廊 ID（URL中）和媒体 ID（图片URL中）是不同的
- 例如：画廊 `https://nhentai.net/g/658455/` (ID=658455)
- 但图片 URL 是 `https://i.nhentai.net/galleries/2345678/1.jpg` (media_id=2345678)
- 如果无法正确提取 media_id，会导致下载错误的内容

**解决方法**：

1. **使用 --debug 选项**查看详细信息：
   ```bash
   python nhentai_dl.py download 658455 --debug --proxy http://127.0.0.1:7890
   ```
   查看日志中的：
   ```
   ✓ 从 JSON 提取: gallery_id=658455, media_id=2345678
   ```

2. **使用 HTML 分析工具**：
   ```bash
   # 在浏览器中访问画廊页面，另存为 HTML
   python analyze_gallery_html.py gallery_658455.html
   ```
   会显示提取的 media_id 和生成的图片 URL

3. **检查网络**：确保代理正常工作，能正确获取完整页面内容

如果问题持续，保存的 HTML 文件（在 `debug/` 目录）可用于诊断。

## 代理配置建议

如果每次都要输入 `--proxy`，可以设置环境变量：

**Windows (临时):**
```cmd
set https_proxy=http://127.0.0.1:7890
python nhentai_dl.py download 123456
```

**Windows (永久):**
在系统环境变量中添加 `https_proxy`。

**Linux/macOS:**
```bash
export https_proxy=http://127.0.0.1:7890
python nhentai_dl.py download 123456
```

或者在 `~/.bashrc` / `~/.zshrc` 中添加上述命令。

## 技术说明

### 工作原理

1. **搜索**：请求 nhentai 搜索页面，解析 JSON 数据或 HTML
2. **加载画廊**：请求画廊页面，从内嵌的 JSON 提取 `media_id` 和页面信息
3. **生成图片地址**：根据 `media_id` 和页码构造 CDN 地址
4. **下载**：多线程并发下载所有页面
5. **打包**：（可选）将图片和元数据打包成 CBZ

### 与 manga18_dl 的关系

本工具复用了 `manga18_dl.py` 中的通用组件：
- HTTP 客户端（重试、代理、超时）
- 文件名清理
- 图片格式嗅探
- CBZ 打包逻辑

但核心逻辑独立实现，因为两个站点的结构完全不同：
- manga18.club：连载漫画，有章节结构
- nhentai.net：单本画廊，扁平结构

## 免责声明

本工具仅供个人学习和离线阅读使用，请勿用于传播或商业用途。请遵守当地法律法规和网站服务条款。

## 许可

与 manga18_dl 项目共享相同许可。


## 搜索功能详解

### 分页支持

nhentai 搜索结果支持分页浏览：

**命令行**：
```bash
# 第一页（默认）
python nhentai_dl.py search "tag:english" --proxy http://127.0.0.1:7890

# 指定页码
python nhentai_dl.py search "tag:english" --page 2 --proxy http://127.0.0.1:7890

# 自定义每页数量（默认25）
python nhentai_dl.py search "tag:english" --page 1 --limit 50
```

**GUI界面**：
- 搜索后会显示"第 N 页"
- 点击"◀ 上一页"或"下一页 ▶"按钮翻页
- 第一页时"上一页"按钮禁用
- 最后一页时"下一页"按钮禁用

### 多层解析策略

nhentai 搜索使用三层解析策略，确保最大的成功率：

1. **JSON数据提取**（最准确）
   - 从页面内嵌的 `JSON.parse()` 提取数据
   - 包含完整的标题、标签、页数信息
   
2. **HTML结构解析**（主要方法）
   - 解析实际的 HTML DOM 结构
   - 提取画廊链接、ID、标题、缩略图
   
3. **备用ID提取**（兜底策略）
   - 提取所有 `/g/数字/` 格式的链接
   - 保证至少能找到画廊ID

### 支持的搜索语法

- **普通关键词**：`english`, `中文标题`, `飞机杯女神连线中`
- **标签搜索**：`tag:english`, `tag:big breasts`, `tag:schoolgirl`
- **作者搜索**：`artist:shindol`, `artist:xxx`
- **原作搜索**：`parody:xxx`
- **角色搜索**：`character:xxx`
- **语言搜索**：`language:chinese`, `language:japanese`
- **组合搜索**：`tag:english tag:schoolgirl -tag:lolicon`（- 表示排除）

### 调试功能

如果搜索没有返回结果，可以使用以下方法调试：

1. **测试脚本**：
   ```bash
   python test_nhentai_search.py
   ```
   会提示输入代理和搜索关键词，并保存HTML到 `debug/` 目录

2. **命令行保存HTML**（需要修改代码）：
   ```python
   results = nhentai.search("关键词", save_html=True)
   ```
   会保存HTML到 `debug/nhentai_search_时间戳.html`

3. **查看日志**：
   搜索时会输出详细日志：
   - 搜索URL
   - 使用的解析方法（JSON/HTML/备用）
   - 找到的结果数量

### 常见问题

**Q: 搜索中文关键词没有结果？**

A: nhentai 主要是英文和日文标题。中文搜索：
- 如果是中文标题，可能网站上没有对应的中文标题
- 尝试用英文或日文关键词
- 使用标签搜索：`tag:chinese`（查找中文本子）

**Q: 搜索返回空结果但网页上有？**

A: 可能的原因：
1. 需要代理：大陆直连nhentai通常被墙
2. 解析失败：运行 `test_nhentai_search.py` 保存HTML，检查页面结构
3. 反爬虫：尝试降低请求频率或更换代理

**Q: 如何搜索特定语言的本子？**

A: 使用语言标签：
- 英文：`tag:english` 或 `language:english`
- 中文：`tag:chinese` 或 `language:chinese`
- 日文：`tag:japanese` 或 `language:japanese`

### 示例

```bash
# 搜索英文本子（第一页）
python nhentai_dl.py search "tag:english" --proxy http://127.0.0.1:7890

# 搜索第2页
python nhentai_dl.py search "tag:english" --page 2 --proxy http://127.0.0.1:7890

# 搜索第3页，每页50条
python nhentai_dl.py search "tag:english" --page 3 --limit 50 --proxy http://127.0.0.1:7890

# 搜索特定作者
python nhentai_dl.py search "artist:shindol" --proxy http://127.0.0.1:7890

# 组合搜索（英文+校园）
python nhentai_dl.py search "tag:english tag:schoolgirl" --proxy http://127.0.0.1:7890

# 搜索中文标题（如果有的话）
python nhentai_dl.py search "飞机杯女神连线中" --proxy http://127.0.0.1:7890

# 浏览搜索结果的多页
python nhentai_dl.py search "tag:chinese" --page 1 --proxy http://127.0.0.1:7890
python nhentai_dl.py search "tag:chinese" --page 2 --proxy http://127.0.0.1:7890
python nhentai_dl.py search "tag:chinese" --page 3 --proxy http://127.0.0.1:7890
```
