# Windows 桌面版（exe）

一个基于 [pywebview](https://pywebview.flowrl.com/) 的桌面窗口，直接加载后端 Web 服务。它复用 Windows 10/11 自带的 **Edge WebView2**，所以 exe 只有几 MB，不含 Python 核心和 OCR 模型。

> 为什么不做成独立离线 exe？核心功能依赖 `torch` + `rapidocr` + 2.8GB 模型，塞进 exe 会到几 GB 且极易打包失败。桌面端走「瘦客户端 + 服务端」模式，和 Android 版共用同一套后端。

## 使用

先把后端跑起来（Docker 或公网地址），然后把 exe 和 `config.json` 放同一目录：

```json
{
  "url": "https://clu.nickchen.dpdns.org",
  "token": "你的访问口令"
}
```

双击 `MangaClub.exe` 即可。也可以命令行传参：

```
MangaClub.exe https://clu.nickchen.dpdns.org 你的口令
```

## 本地打包（需 Windows 机器）

前提：Windows 10/11，Python 3.11，已装 Edge WebView2 Runtime（系统一般自带）。

```bat
cd desktop
pip install -r requirements.txt
pip install pyinstaller
pyinstaller --clean manga-club.spec
```

产物在 `desktop/dist/MangaClub.exe`。

## CI 打包

`.github/workflows/windows-exe.yml` 会在 `windows-latest` runner 上自动构建并上传 artifact。触发方式：

- 推送 tag `v*`
- 手动在 Actions 页面点 Run workflow

下载 artifact 里的 `MangaClub.exe` 即可分发。

## 常见问题

**双击没反应 / 白屏**：确认 Edge WebView2 Runtime 已安装。可从微软官网下载 Evergreen Runtime。

**连不上后端**：检查 `config.json` 的 `url` 是否带 `https://`、`token` 是否正确。后端需设置 `MANGA_TOKEN` 口令。

**想改窗口大小**：编辑 `desktop/main.py` 里的 `width` / `height`。
