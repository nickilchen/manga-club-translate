# Windows 桌面版（exe）

**自包含应用**：exe 内置了完整后端（FastAPI + 抓取 + 翻译 + WebUI）。双击即用，不需要部署服务器、不依赖任何远程域名。启动时在 `127.0.0.1` 起一个本地服务，界面用系统自带的 Edge WebView2 显示，数据只在本机流转。

## 使用

直接双击 `MangaClub.exe`。首次运行会在 exe 同目录创建 `outputs/`（存放下载和汉化产物）。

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

### 高级配置（可选）

exe 同目录的 `desktop_config.json`：

```json
{
  "port": 0,
  "ocr_url": "https://你的OCR服务地址"
}
```

- `port`：本地服务端口，`0` 表示自动分配空闲端口（推荐）
- `ocr_url`：OCR 在线服务地址，一般不用改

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
