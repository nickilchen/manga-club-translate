# Android APK（WebView 壳）

一个最小的原生 Android 应用，用 WebView 加载后端 Web 服务。后端地址和口令写在 `app/src/main/assets/config.json`：

```json
{"url": "https://clu.nickchen.dpdns.org", "token": ""}
```

> Python 后端（含 torch / 2.8GB 模型）无法在 Android 上原生运行，所以 APK 走「瘦客户端 + 服务端」模式，和 Windows exe 共用同一后端。

## 修改后端地址

打包前编辑 `app/src/main/assets/config.json` 的 `url` 和 `token`，或直接改 `MainActivity.java` 顶部的 `DEFAULT_URL`。

## 本地构建（需 Android SDK）

前提：装好 Android SDK（API 34）+ JDK 17，设置 `ANDROID_HOME`。

```bash
cd mobile
./gradlew assembleRelease
```

产物：`mobile/app/build/outputs/apk/release/app-release-unsigned.apk`（未签名，需签名后安装）。

## CI 构建

`.github/workflows/android-apk.yml` 在 Ubuntu runner 上用 `setup-android` 装 SDK 后构建，并上传 artifact。触发方式：

- 推送 tag `v*`
- 手动 Run workflow

## 签名（正式发布）

CI 产出的是未签名 APK，仅用于内测。正式发布需要在 `app/build.gradle` 加签名配置，并把 keystore 作为 GitHub Secrets 保存。当前仓库不含任何密钥。
