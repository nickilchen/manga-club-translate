# Windows 桌面版（exe）

**自包含 + 完整离线应用**：exe 内置了完整后端（FastAPI + 抓取 + OCR + 翻译 + WebUI）。双击即用，不需要部署服务器、不需要 API key、不依赖任何远程域名或在线翻译接口——**识别和翻译都在本机完成**。启动时在 `127.0.0.1` 起一个本地服务，界面用系统自带的 Edge WebView2 显示，数据只在本机流转。

## 使用

直接双击 `MangaClub.exe`。首次运行会在 exe 同目录创建 `outputs/`（存放成品）。首次汉化时会自动下载所需模型（约 1GB，国内镜像，仅此一次），之后完全离线可用。

**查看版本**：窗口标题栏、WebUI 顶栏的版本徽标、以及 exe 右键「属性 → 详细信息」里的
`产品版本/文件版本` 三处都会显示同一个版本号。版本号唯一来源是 `src/version.py`。

### 引擎说明（默认完整离线）

默认引擎 `localmt`：**本地 RapidOCR 识别 + 本地 NLLB-200 翻译**（英/日/韩 → 中），全程不联网。界面右上角「OCR」「离线翻译」两个绿灯亮起即表示就绪。

- 中英识别模型随 exe 打包，开箱即用。
- 韩/日识别模型、NLLB 翻译模型在**首次使用时自动下载**，存放到 exe 同目录的 `models/`。
- 下载走国内镜像（ModelScope 双域名 + 可选自定义镜像 `MANGA_TRANSLATE_MIRROR`），失败自动换源；模型只需下载一次，升级/重装 exe 不会丢。
- NLLB 模型约 850MB（量化 ONNX），CPU 翻译每句约 2~4 秒。

在 `desktop_config.json` 里可切换引擎：

```json
{
  "port": 0,
  "engine": "localmt"
}
```

| engine | 识别 | 翻译 | 联网 |
|---|---|---|---|
| `localmt`（默认） | 本地 RapidOCR | 本地 NLLB | **否，完整离线** |
| `ocr` | 本地 RapidOCR | 在线免费接口 | 是（翻译） |
| `local` | 外部 manga-ocr 服务 | 外部服务 | 否（需自行部署服务） |
| `v3` | 韩漫流水线：RT-DETR 检测 + DBNet 行分割 + Qota/FT OCR | 本机翻译链（可选 Tri-1.8B） | 否（模型自动下载到 exe 同目录 `models/v3`） |

> `v3` 是 v3.2 整页流水线，专为韩漫条漫优化。核心模型约 73MB，首次使用时自动下载；
> SAM / LaMa / Manga-ft / Tri 等增强模型可选，缺失时自动降级，不影响启动。
> 模型固定放在 exe 同目录 `models/v3/`，升级 exe 不会丢。

- `port`：本地服务端口，`0` 表示自动分配空闲端口（推荐）
- 只有选 `ocr` 引擎才需要 `manga18_config.json`（在线翻译 API）；`localmt` 完全不需要

## 本地打包（需 Windows 机器）

前提：Windows 10/11，Python 3.11，已装 Edge WebView2 Runtime（系统一般自带）。

```bat
cd desktop
pip install -r requirements.txt
pip install pyinstaller
pyinstaller --clean manga-club.spec
```

产物在 `desktop/dist/MangaClub.exe`（含内置后端 + OCR + 离线翻译引擎，约 80~100 MB；翻译模型不内置，首次运行自动下载到 exe 同目录）。

## CI 打包

`.github/workflows/windows-exe.yml` 会在 `windows-latest` runner 上自动构建，产物上传到同名 Release。触发方式：

- 推送 tag `v*`
- 手动在 Actions 页面点 Run workflow

**版本号随 tag 自动更新**：推送 `v1.2.0` 这类 tag 时，CI 会先把版本号写回
`src/version.py`，再打包。所以 Release 里 exe 的文件属性、窗口标题、WebUI 显示的都是
`1.2.0`。本地手动打包默认显示 `1.0.0`；要指定版本先跑
`python set_version.py v1.2.0` 再 `pyinstaller --clean manga-club.spec`。

## 常见问题

**双击没反应 / 白屏**：确认 Edge WebView2 Runtime 已安装（微软官网下载 Evergreen Runtime）。

**首次汉化很慢 / 看到下载进度**：正常，正在下载 NLLB 翻译模型（约 850MB）和韩/日识别模型，仅此一次，之后离线秒开。

**离线翻译模型下载失败**：确认能访问 `modelscope.cn`；如公司在防火墙后，可用环境变量 `MANGA_TRANSLATE_MIRROR` 指定自定义镜像前缀。也可切换 `engine=ocr` 用在线翻译先顶上。

**提示翻译 API 错误**：默认 `localmt` 不需要 API key；只有切到 `ocr` 引擎才需要检查 `manga18_config.json`。

**想改窗口大小**：编辑 `desktop/main.py` 里的 `width` / `height`。

**出错弹窗**：exe 同目录会生成 `error.log`，把内容发出来即可定位问题。
