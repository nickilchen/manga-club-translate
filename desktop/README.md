# Windows 桌面版（exe）

**自包含应用**：exe 内置了完整后端（FastAPI + 抓取 + 翻译 + WebUI）。双击即用，不需要部署服务器、不依赖任何远程域名。启动时在 `127.0.0.1` 起一个本地服务，界面用系统自带的 Edge WebView2 显示，数据只在本机流转。

## 使用

直接双击 `MangaClub.exe`。首次运行会在 exe 同目录创建 `outputs/`（存放下载和汉化产物）。界面右上角「OCR」灯变绿即表示内置识别引擎就绪；首次汉化外语漫画时会自动下载对应识别模型（国内镜像，仅此一次）。

### 配置翻译 API（汉化功能需要）

翻译调用在线 OpenAI 兼容接口。在 exe 同目录创建 `manga18_config.json`：

```json
{
  "api_base": "https://open.bigmodel.cn/api/paas/v4",
  "api_key": "你的API密钥",
  "model": "glm-4v-plus"
}
```

也支持智谱、Gemini 等任何 OpenAI 兼容服务；不填则使用程序内置默认地址（仍需有效 key）。不配这个文件也能打开程序、搜索和浏览，仅汉化时会提示缺 key。

### OCR（默认内置，开箱即用）

exe **内置 RapidOCR 引擎**，识别在本机完成，不依赖任何 OCR 服务，也不用配。

- 中英识别模型随 exe 打包，开箱即用；韩文/日文识别模型**首次使用时自动下载**，存放在 exe 同目录的 `models/`。
- 下载走国内镜像（ModelScope 为主、hf-mirror 备用），带 SHA256 校验，失败自动换源重试。
- 模型只需下载一次，之后离线可用；升级/重装 exe 不会丢（模型放在 exe 外面）。

如果你想改用外部的 manga-ocr 服务（例如已自行部署），在 `desktop_config.json` 里配置：

```json
{
  "port": 0,
  "engine": "local",
  "ocr_url": "http://127.0.0.1:8000"
}
```

- `port`：本地服务端口，`0` 表示自动分配空闲端口（推荐）
- `engine`：`ocr`（默认，内置）或 `local`（外部 manga-ocr 服务）
- `ocr_url`：仅 `engine=local` 时生效，外部服务地址

> 注意：`engine=ocr` 模式下识别本地做、翻译调用在线接口（免费接口首选腾讯，国内可达）；如需完全离线翻译需自行部署 manga-ocr 服务并切到 `engine=local`。

## 本地打包（需 Windows 机器）

前提：Windows 10/11，Python 3.11，已装 Edge WebView2 Runtime（系统一般自带）。

```bat
cd desktop
pip install -r requirements.txt
pip install pyinstaller
pyinstaller --clean manga-club.spec
```

产物在 `desktop/dist/MangaClub.exe`（含内置后端，约几十 MB）。

## CI 打包

`.github/workflows/windows-exe.yml` 会在 `windows-latest` runner 上自动构建，产物上传到同名 Release。触发方式：

- 推送 tag `v*`
- 手动在 Actions 页面点 Run workflow

## 常见问题

**双击没反应 / 白屏**：确认 Edge WebView2 Runtime 已安装（微软官网下载 Evergreen Runtime）。

**提示翻译 API 错误**：检查 `manga18_config.json` 的 `api_key` 是否有效。

**想改窗口大小**：编辑 `desktop/main.py` 里的 `width` / `height`。

**出错弹窗**：exe 同目录会生成 `error.log`，把内容发出来即可定位问题。
