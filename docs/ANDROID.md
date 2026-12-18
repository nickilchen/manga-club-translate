# 安卓端方案

> 结论先说：**阶段一继续用 WebView 壳 + 服务端阅读器（已实现，改 5 处就能用）；
> 阶段二按需做原生 Compose 阅读器，共用同一套 HTTP 接口。**
> 不建议一上来写原生 —— 真正的成本不在 UI，而在 OCR/翻译/存储，那些注定在服务端。

---

## 1. 现状与问题

当前 `mobile/` 是一个 77 行的 WebView 壳，只做了 `loadUrl`。实测有三个硬伤：

| 问题 | 原因 | 后果 |
|---|---|---|
| 返回键直接退出 App | `findViewById(android.R.id.content)` 拿到的是 `FrameLayout`，不是 WebView，`canGoBack()` 恒为 false | 在阅读器里按返回 = 退出，没法回书架 |
| 点「下载 CBZ」没反应 | WebView 默认不处理下载 | 手机上拿不到成品 |
| 点「看书 →」没反应 | 链接是 `target="_blank"`，WebView 默认不开新窗口 | 进不去阅读器 |

这三处已在本次改动中修掉（`MainActivity.java`），另外补了：系统下载器接管（带 Cookie）、
`requestFullscreen` 全屏、深色状态栏、站外链接跳系统浏览器、`start` 可配置为 `/reader`。

**能用到什么程度**：WebView 方案下，阅读器就是 `reader.html`，条漫滚动、单页/双页、缩放、
原文↔译文、进度同步、在线直读全都有，且**三端同一份代码**。缺点是首屏依赖网络、
离线只能靠浏览器缓存、手势比原生略钝。

---

## 2. 三条路线对比

| | A. 增强 WebView（当前） | B. 原生 Compose 阅读器 | C. Flutter / RN |
|---|---|---|---|
| 开发量 | 1~2 天 | 2~3 周 | 1~2 周 |
| 阅读体验 | 好（滚动/缩放够用） | 最好（120Hz 跟手、预加载可控） | 好 |
| 离线能力 | 弱（依赖 HTTP 缓存） | 强（Room + 文件缓存 + 断点续传） | 中 |
| 包体 | ~2MB | ~6MB | ~15MB |
| 与后端耦合 | 页面级（改 UI 要发版？不用，服务端改） | 接口级（后端要保 API 稳定） | 接口级 |
| 维护成本 | 最低（和 Web 共用） | 高（Kotlin/Compose 单独一套） | 中 |

**推荐节奏**

1. **阶段一（现在）**：发增强版 WebView APK。它解决「手机上能不能看」。
2. **阶段二（有明确痛点再做）**：原生阅读器只做**阅读**这一件事，书架/汉化仍走 Web。
   触发条件（满足任意两条再做）：日活 > 50、用户抱怨翻页卡、需要离线通勤看、
   需要后台批量下载。

---

## 3. 阶段一：WebView 壳（已完成）

### 3.1 配置

`mobile/app/src/main/assets/config.json`：

```json
{"url": "https://your-server", "token": "访问口令", "start": "/reader"}
```

- `start`：启动页。`/reader` 直接进书架；`/` 进汉化控制台。
- 改了 `url` 不用改代码，重新打包即可；也可以在 `MainActivity.DEFAULT_URL` 里改默认值。

### 3.2 已实现的细节

| 能力 | 实现 | 注意 |
|---|---|---|
| 返回键 | 持有 `WebView` 字段；`canGoBack()` → `goBack()`，否则回起始页，再按才退出 | 阅读器里按返回回书架，符合直觉 |
| 下载 | `DownloadListener` → `DownloadManager`，带上 `CookieManager` 的 Cookie | 口令鉴权靠 Cookie，不带就是 401 |
| 新窗口 | `setSupportMultipleWindows(true)` + `onCreateWindow` 在当前 WebView 打开 | 不开弹窗，避免多窗口管理 |
| 全屏 | `onShowCustomView/onHideCustomView` + `SYSTEM_UI_FLAG_IMMERSIVE_STICKY` | 阅读器 ⛶ 按钮生效 |
| 深色 | 主题 `Theme.Material.NoActionBar` + 状态栏/导航栏 `#0e1013` | 进入阅读不闪白 |
| 明文 HTTP | `usesCleartextTraffic="true"` + `MIXED_CONTENT_ALWAYS_ALLOW` | 内网自建后端常用 http |
| 字体缩放 | `setTextZoom(100)` | 系统大字号不会撑坏阅读器布局 |
| 站外链接 | `shouldOverrideUrlLoading` 判断 host，外链交系统浏览器 | 「申请 Key」不会把 App 困住 |

### 3.3 构建

```bash
cd mobile
./gradlew assembleRelease        # 需要 Android SDK 34 + JDK 17
# 产物：app/build/outputs/apk/release/app-release-unsigned.apk
```

CI：`.github/workflows/android-apk.yml`，推 `v*` tag 或手动触发，产物随 Release 上传。

---

## 4. 阶段二：原生阅读器（方案）

### 4.1 只做阅读，不做汉化

手机上跑 OCR + NLLB 不现实（模型 850MB、CPU 一页 3~5 秒、发热）。
**汉化留在服务端**，App 只负责：书架、阅读、下载缓存、进度同步。

```
┌─────────────────────────── Android App (Kotlin) ───────────────────────────┐
│  Compose UI                                                                │
│   ├─ LibraryScreen   书架（LazyVerticalGrid + Coil）                        │
│   ├─ ReaderScreen    HorizontalPager / LazyColumn（条漫）                    │
│   └─ SettingsScreen  服务器地址、口令、预加载页数、阅读方向                    │
│  Data                                                                      │
│   ├─ Retrofit + OkHttp（Cookie 鉴权）                                       │
│   ├─ Room：Manga / Chapter / Progress / DownloadTask                       │
│   ├─ Coil：图片加载 + 磁盘 LRU（256MB）                                      │
│   └─ WorkManager：整话下载（可断点、可约束「仅 Wi-Fi」）                       │
└───────────────────────────────────┬────────────────────────────────────────┘
                                    │ HTTP（同一套接口，Web 端也在用）
                        ┌───────────▼───────────┐
                        │  webapp:7860           │
                        │  书架/章节/进度/代理     │
                        └───────────┬───────────┘
                                    │
                        ┌───────────▼───────────┐
                        │  OCR + LLM/GPU 推理     │
                        └────────────────────────┘
```

### 4.2 接口契约（App 只需要这 6 个）

| 方法 | 路径 | 参数 | 返回 |
|---|---|---|---|
| GET | `/api/library` | — | `{items:[{title,chapters,pages,translated_chapters,cover,progress}],progress:{}}` |
| GET | `/api/library/{title}` | — | `{title,chapters:[{number,label,pages,zh_pages,has_zh}]}` |
| GET | `/api/read/chapter` | `title,chapter,variant=zh\|src` | `{pages:[{name,url,w,h}],variant,zh_available}` |
| POST | `/api/progress` | `{title,chapter,page,total}` | `{ok,item}` |
| GET | `/api/proxy` | `u,referer` | 图片字节（在线直读用） |
| GET | `/api/read/online` | `url,cookie` | `{pages:[{remote,url}]}` |

鉴权：`?t=<口令>` 首次访问后服务端下发 `manga_tk` Cookie，之后所有请求带 Cookie 即可
（`CookieJar` 用 `PersistentCookieJar` 或 OkHttp 默认 + `SharedPreferences` 持久化）。

**兼容性约定**：这些字段一旦发布就不要改名；新增字段必须可选。
Web 端和 App 端同时依赖它，改字段等于同时挂两个客户端。

### 4.3 阅读器实现要点

```kotlin
// 条漫：一个 LazyColumn，按页高估算占位，避免滚动跳
LazyColumn(state = listState) {
    items(pages, key = { it.name }) { page ->
        AsyncImage(
            model = ImageRequest.Builder(ctx)
                .data(page.url)
                .crossfade(120)
                .build(),
            contentDescription = null,
            modifier = Modifier.fillMaxWidth()
                .aspectRatio(page.w.toFloat() / page.h)   // 服务端已给尺寸，占位精确
        )
    }
}

// 单页/双页：HorizontalPager，RTL 漫画把 reverseLayout = true
val pager = rememberPagerState(pageCount = { pages.size })
HorizontalPager(state = pager, reverseLayout = rtl) { i ->
    ZoomableImage(pages[i].url)      // 双指缩放用 transformable + detectTransformGestures
}
```

- **预加载**：`pager.currentPage + 1..+3` 用 `imageLoader.enqueue` 预热；条漫用
  `LazyColumn` 的 `prefetch` 默认行为即可。
- **进度**：`snapshotFlow { pager.currentPage }` debounce 800ms → `POST /api/progress`；
  离线时先写 Room，联网后 `WorkManager` 补传。
- **深色/沉浸**：`WindowCompat.setDecorFitsSystemWindows(false)`，阅读页隐藏系统栏，
  点击中间切换工具栏（与 Web 端一致的交互）。
- **省流量**：只在 Wi-Fi 预加载下一页；移动网只加载当前页。

### 4.4 离线下载

服务端产物是「散图 + CBZ」。App 两种取法：

| 方案 | 做法 | 优点 | 缺点 |
|---|---|---|---|
| 逐页缓存 | Coil 磁盘缓存 + WorkManager 预取整话 | 实现简单、可边下边看 | 一话几十个请求 |
| CBZ 整包 | 下载 `/api/download?rel=...cbz`，本地解压 | 一次请求、天然断点 | 需要解压和存储管理 |

推荐：**在线看用逐页缓存，离线看用 CBZ 整包**（`/api/download` 已支持 RFC 5987 中文名）。
解压用 `ZipInputStream` 到 `filesDir/manga/<title>/<chapter>/`，配 Room 记录状态。

### 4.5 工程结构

```
android/
├── app/src/main/java/com/nickchen/mangaclub/
│   ├── MainActivity.kt
│   ├── data/{Api.kt, Db.kt, Repo.kt, CookieStore.kt}
│   ├── ui/{LibraryScreen.kt, ReaderScreen.kt, SettingsScreen.kt, theme/}
│   └── work/DownloadWorker.kt
├── app/build.gradle.kts        # compose-bom, coil, retrofit, room, work
└── gradle/libs.versions.toml
```

依赖（关键几个）：

```kotlin
implementation(platform("androidx.compose:compose-bom:2024.09.03"))
implementation("androidx.compose.material3:material3")
implementation("androidx.activity:activity-compose:1.9.2")
implementation("androidx.navigation:navigation-compose:2.8.0")
implementation("io.coil-kt:coil-compose:2.7.0")
implementation("com.squareup.retrofit2:retrofit:2.11.0")
implementation("androidx.room:room-runtime:2.6.1")
implementation("androidx.work:work-runtime-ktx:2.9.1")
```

### 4.6 里程碑与验收

| 阶段 | 内容 | 工期 | 验收 |
|---|---|---|---|
| M1 | 壳修复 + 阅读器可用（本次） | 1 天 | 手机能进书架、翻页、看译文、下载 CBZ |
| M2 | 原生书架 + 阅读器（只读） | 1 周 | 100 话书架冷启动 < 1.5s；条漫滚动 60fps |
| M3 | 离线下载 + 进度同步 | 1 周 | 飞行模式可看已下载话；进度与 Web 一致 |
| M4 | 打磨（预加载、手势、深色、平板双栏） | 3~5 天 | 崩溃率 < 0.5%，首屏 < 1s |

### 4.7 风险

| 风险 | 影响 | 对策 |
|---|---|---|
| 站点/服务端地址变化 | App 打不开 | 设置页可改地址 + 扫码配置；启动时探活给明确提示 |
| WebView 版本碎片 | 阅读器 JS 特性不兼容 | 只用 ES2017 语法；`minSdk 21` 但建议 23+ |
| 大图 OOM | 长条漫 858×9600 | Coil `size(1080)` 限制解码尺寸；`largeHeap` 只是兜底 |
| 版权/合规 | 上架被拒 | 自用侧载；不发布到应用商店，或只做「本地文件阅读器」 |

---

## 5. 打包与签名

当前 CI 产出**未签名** APK，只能内测。正式分发要加签名：

```groovy
// app/build.gradle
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

GitHub Secrets 存 `KEYSTORE_BASE64`（`base64 -w0 release.jks`）、`KEYSTORE_PASS`、
`KEY_ALIAS`、`KEY_PASS`；CI 里解码成文件再构建。**keystore 绝不进仓库。**

---

## 6. 为什么不做「手机本地汉化」

| 项 | 服务端 | 手机 |
|---|---|---|
| OCR 模型 | RapidOCR + PP-OCRv5（~100MB） | 可跑，但一页 3~8 秒、发热 |
| 翻译 | NLLB ONNX 或 LLM | 7B 模型要 4GB 内存，中端机跑不动 |
| 嵌字 | Pillow 抹字回填 | 可行但慢，且耗电 |
| 批量 | 并发 4~8 页 | 串行，一本 50 话要几小时 |

结论：手机只做「看」，把算力留在有 GPU 的那台机器上。这也正好是 GPU 支持的价值 ——
服务端一张 4090 能同时服务十几个手机端。

---

## 7. 相关文档

- 阅读器接口与前端：[READER.md](READER.md)
- 大模型与 GPU 部署：[LLM_GPU.md](LLM_GPU.md)
- 构建 APK：[BUILD_APK.md](BUILD_APK.md)
