# 快速开始指南

本项目支持两个漫画站点的下载，根据你的需求选择相应的工具。

## 🎯 选择合适的工具

### manga18.club - 适合连载漫画
- ✅ 连载漫画（如 Secret Class）
- ✅ 需要翻译成中文
- ✅ 有图形界面
- ✅ 支持多种翻译引擎

**使用：** `manga18_dl.py` + `manga18_gui.py`

### nhentai.net - 单本画廊下载
- ✅ 单本画廊
- ✅ 批量下载
- ✅ 简单快速
- ❌ 不支持翻译（原图下载）

**使用：** `nhentai_dl.py`

---

## 🚀 manga18.club 快速开始

### 图形界面（推荐新手）

**方法1：使用统一界面（推荐）**
1. **首次运行**：双击 `setup_env.bat`（安装依赖）
2. **启动**：双击 `start_unified_gui.bat`
3. 选择 **manga18.club** 标签页
4. **配置代理**：在界面中填入 `http://127.0.0.1:7890`
5. **搜索或输入地址** → **选择章节** → **点击下载**

**方法2：使用专用界面**
1. **首次运行**：双击 `setup_env.bat`（安装依赖）
2. **启动**：双击 `start_gui.bat`
3. **配置代理**：在界面中填入 `http://127.0.0.1:7890`
4. **搜索或输入地址** → **选择章节** → **点击下载**

### 命令行

```bash
# 搜索
python manga18_dl.py search "secret class" --proxy http://127.0.0.1:7890

# 下载最近5章
python manga18_dl.py download https://manga18.club/manhwa/secret-class \
    --latest 5 --proxy http://127.0.0.1:7890

# 翻译成中文（需要 API Key）
python manga18_dl.py translate https://manga18.club/manhwa/secret-class \
    --chapters 1-5 --api-key sk-xxxx

# 零成本翻译（本地 OCR）
python manga18_dl.py translate https://manga18.club/manhwa/secret-class \
    --chapters 1-5 --engine ocr
```

**详细文档：** [README.md](./README.md)

---

## 🚀 nhentai.net 快速开始

### 图形界面（推荐新手）

**使用统一界面：**
1. **启动**：双击 `start_unified_gui.bat`
2. 选择 **nhentai.net** 标签页
3. **配置代理**：填入 `http://127.0.0.1:7890`
4. **搜索**：输入关键词（如 `tag:english`）或标签
5. **双击结果**：将ID复制到下载框
6. **点击下载**：开始批量下载

### 命令行

```bash
# 搜索（需要代理）
python nhentai_dl.py search "tag:english" --proxy http://127.0.0.1:7890

# 下载单个
python nhentai_dl.py download 177013 --proxy http://127.0.0.1:7890

# 批量下载
python nhentai_dl.py download 177013 123456 789012 \
    --proxy http://127.0.0.1:7890 --cbz

# 打包 CBZ 并清理源文件
python nhentai_dl.py download 177013 \
    --proxy http://127.0.0.1:7890 --cbz --no-keep-images
```

### Windows 快捷方式

双击 `start_nhentai.bat` 后输入命令（会自动加 `python nhentai_dl.py`）：

```
download 177013 --proxy http://127.0.0.1:7890
```

**详细文档：** [NHENTAI_README.md](./NHENTAI_README.md)

---

## ⚙️ 代理设置

两个站点在大陆都需要代理才能访问。

### 方法1: 每次指定（推荐）

```bash
--proxy http://127.0.0.1:7890
```

### 方法2: 环境变量

**Windows (临时):**
```cmd
set https_proxy=http://127.0.0.1:7890
```

**Windows (永久):**
在系统环境变量中添加 `https_proxy`

**Linux/macOS:**
```bash
export https_proxy=http://127.0.0.1:7890
```

### 常见代理端口

- **Clash**: 7890
- **v2rayN**: 10809
- **SSR**: 1080

在代理软件中查看 "HTTP 端口" 或 "本地端口"。

---

## 📁 输出结果

### manga18.club

```
输出目录/
└── Secret Class/
    ├── Chapter 1/
    │   ├── 001.jpg
    │   ├── 002.jpg
    │   └── ...
    ├── Chapter 1.cbz       (如果使用 --cbz)
    └── Chapter 2/
        └── _zh/             (翻译结果)
            ├── 001.jpg
            └── ...
```

### nhentai.net

```
nhentai_downloads/
├── [177013] Metamorphosis/
│   ├── 001.jpg
│   ├── 002.jpg
│   └── ...
└── [177013] Metamorphosis.cbz   (如果使用 --cbz)
```

---

## 🔧 故障排除

### 连接失败 / HTTP 403

**原因：** 未使用代理或代理配置错误

**解决：**
1. 确认代理软件正在运行
2. 检查代理端口（在代理软件设置中查看）
3. 添加 `--proxy http://127.0.0.1:端口号`

### 下载中断

**解决：** 直接重新运行相同命令，已下载的文件会自动跳过

### Python 版本过低

**解决：** 需要 Python 3.8+，从 [python.org](https://www.python.org/downloads/) 下载安装

### Windows 没有图形界面

**原因：** Python 安装时未勾选 tcl/tk

**解决：** 重新安装 Python，勾选 "tcl/tk" 选项，或者使用命令行版本

---

## 💡 使用技巧

### manga18.club

1. **首次翻译建议用 `--engine ocr`**（零成本，无需 API Key）
2. **质量优先用 `--engine ppocr`**（在线服务，需要免费令牌）
3. **完全离线用 `--engine umi`**（需要先安装 Umi-OCR 程序）
4. **使用 `--dry-run`** 可以预览会下载哪些章节而不实际下载

### nhentai.net

1. **搜索支持标签语法**：`tag:english`、`artist:xxx`
2. **批量下载时一次不要超过 10 个**，避免触发限流
3. **使用 `--cbz`** 可以直接用漫画阅读器打开
4. **`--no-keep-images`** 可以节省磁盘空间（只保留 CBZ）

---

## 📚 更多资源

- **manga18.club 完整文档：** [README.md](./README.md)
- **nhentai.net 完整文档：** [NHENTAI_README.md](./NHENTAI_README.md)
- **项目架构说明：** `.workbuddy/memory/MEMORY.md`
- **测试文件：** `test_nhentai.py`（验证功能是否正常）

---

## ⚠️ 免责声明

本工具仅供个人学习和离线阅读使用，请勿用于传播或商业用途。请遵守当地法律法规和网站服务条款。
