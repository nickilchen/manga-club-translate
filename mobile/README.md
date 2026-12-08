# Android APK（WebView 壳）

一个原生 Android 应用，用 WebView 加载后端 Web 服务（控制台 + 阅读器）。后端地址、口令和启动页写在 `app/src/main/assets/config.json`：

```json
{"url": "https://clu.nickchen.dpdns.org", "token": "", "start": "/reader"}
```

| 字段 | 说明 |
|---|---|
| `url` | 后端地址（http/https 都行，内网自建也可以） |
| `token` | 访问口令，对应服务端 `MANGA_TOKEN`；没设就留空 |
| `start` | 启动页：`/reader` 直接进书架，`/` 进汉化控制台 |

> Python 后端（OCR / 翻译 / 模型）无法在 Android 上原生运行，所以 APK 走「瘦客户端 + 服务端」模式，和 Windows exe 共用同一后端。手机只负责看，算力留在服务端。

## 已处理的原生细节

WebView 默认不管的事，这里都接管了（少一件体验就断）：

- **返回键**：先退全屏 → 再站内后退 → 回起始页 → 才退出
- **下载**：CBZ/ZIP 交给系统 `DownloadManager`，自动带 Cookie（口令鉴权）
- **新窗口**：`target="_blank"`（控制台「看书 →」）在当前 WebView 打开
- **全屏**：阅读器 ⛶ 走 `requestFullscreen()` → `onShowCustomView`
- **深色状态栏**：阅读器黑底不割裂
- **明文 HTTP**：内网自建后端可直接用
- **字体缩放**：固定 `textZoom=100`，系统大字号不撑坏布局
- **站外链接**：跳系统浏览器，不把 App 困住

## 本地构建（需 Android SDK）

前提：装好 Android SDK（API 34）+ JDK 17，设置 `ANDROID_HOME`。

```bash
cd mobile
./gradlew assembleRelease
```

产物：`mobile/app/build/outputs/apk/release/app-release-unsigned.apk`（未签名，需签名后安装）。

## CI 构建

`.github/workflows/android-apk.yml` 在 Ubuntu runner 上构建并上传 artifact。触发方式：

- 推送 tag `v*`
- 手动 Run workflow

## 签名（正式发布）

CI 产出的是未签名 APK，仅用于内测。正式发布需要在 `app/build.gradle` 加签名配置，并把 keystore 作为 GitHub Secrets 保存。当前仓库不含任何密钥。

细节见 [../docs/BUILD_APK.md](../docs/BUILD_APK.md)；方案与原生路线见 [../docs/ANDROID.md](../docs/ANDROID.md)。
