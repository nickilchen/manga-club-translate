# 构建 Android APK

APK 是一个 WebView 壳，加载服务端的控制台 + 阅读器。**不含 OCR/翻译**（那些在服务端跑）。

## 1. 先改配置

`mobile/app/src/main/assets/config.json`：

```json
{"url": "https://your-server", "token": "访问口令", "start": "/reader"}
```

| 字段 | 说明 |
|---|---|
| `url` | 后端地址，http/https 都行（内网自建也可以） |
| `token` | 访问口令，对应服务端 `MANGA_TOKEN`；没设就留空 |
| `start` | 启动页：`/reader` 直接看书架，`/` 进汉化控制台 |

也可以改 `MainActivity.java` 顶部的 `DEFAULT_URL` 作为兜底。

## 2. 本地构建

前提：Android SDK（API 34）+ Build-Tools 34 + JDK 17。

```bash
cd mobile
./gradlew assembleRelease
```

产物：`app/build/outputs/apk/release/app-release-unsigned.apk`。

安装到手机（未签名也能装，需要允许「未知来源」）：

```bash
adb install -r app/build/outputs/apk/release/app-release-unsigned.apk
```

## 3. CI 构建

`.github/workflows/android-apk.yml`：

- 推 `v*` tag 自动构建，产物上传 Release
- 也可在 Actions 页面手动 Run workflow

CI 产出未签名 APK，仅内测用。

## 4. 签名（正式分发）

1. 生成 keystore：

```bash
keytool -genkeypair -v -keystore release.jks -keyalg RSA -keysize 2048 \
  -validity 10000 -alias manga
```

2. `app/build.gradle` 加签名配置：

```groovy
android {
    signingConfigs {
        release {
            storeFile file(System.getenv("KEYSTORE_PATH") ?: "release.jks")
            storePassword System.getenv("KEYSTORE_PASS")
            keyAlias System.getenv("KEY_ALIAS")
            keyPassword System.getenv("KEY_PASS")
        }
    }
    buildTypes { release { signingConfig signingConfigs.release } }
}
```

3. GitHub Secrets：`KEYSTORE_BASE64`（`base64 -w0 release.jks`）、`KEYSTORE_PASS`、
`KEY_ALIAS`、`KEY_PASS`。CI 里解码成文件再构建。

**keystore 绝不进仓库**，丢了就没法覆盖升级已装的 App。

## 5. 常见问题

| 现象 | 原因 | 处理 |
|---|---|---|
| 白屏 | 地址错 / 服务没起 / 明文 http 被拦 | 先手机浏览器打开同一地址；本项目已开 `usesCleartextTraffic` |
| 一直转圈后 401 | `token` 没填或不对 | 改成服务端 `MANGA_TOKEN` 的值 |
| 点下载没反应 | 旧版本（未接管 DownloadListener） | 用当前版本；下载在系统通知栏 |
| 返回键直接退出 | 旧版本 bug（`findViewById` 取错 View） | 已修，更新 APK |
| 页面字特别大 | 系统字体缩放 | 已固定 `textZoom=100` |
| 视频/图片全屏没反应 | 未实现 `onShowCustomView` | 已实现 |

## 6. 相关

- 安卓方案（路线对比、原生 Compose 计划、接口契约）：[ANDROID.md](ANDROID.md)
- 阅读器：[READER.md](READER.md)
