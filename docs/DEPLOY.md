# 部署说明（网页版）

这个目录里有两种用法：**命令行**（`manga_pipeline.py`）和**网页控制台**（`webapp.py`）。
网页版就是把同一套流水线挂到 HTTP 上，浏览器里点几下就能出成品 —— 部署要跑起来的是它。

---

## 1. 两个服务

| 服务 | 作用 | 默认端口 | 能不能省 |
|---|---|---|---|
| `manga-ocr`（另一个仓库） | 识别日/英/韩文字 + 离线翻译 + 出汉化图 | 8000 | **不能省**，`engine=local` 全靠它 |
| `webapp.py`（本目录） | 网页界面、任务调度、产物下载 | 8080 | 想只用命令行就能省 |

两个都要起。顺序无所谓，网页这边连不上 OCR 会在顶栏亮红灯，不会崩。

```bash
# ① OCR 服务（在 manga-ocr 仓库目录里）
python app.py                     # 监听 0.0.0.0:8000

# ② 网页控制台（在本目录里）
python webapp.py --host 127.0.0.1 --port 8080
```

Windows 双击 `start_web.bat`，Linux/macOS 用 `./start_web.sh`。

打开 <http://127.0.0.1:8080> 就是界面：左边搜漫画 → 右边勾话 → 「开始汉化」→ 任务区出成品。

界面的三个实用细节：

- **选漫画**：可以搜标题，也可以点「站上最新」翻页。列表按页取（`?page=N`），
  同一页有缓存、翻页有最小间隔，**不会反复打站点**；当前连的是镜像站还是真站，
  顶部横幅会写清楚。
- **选话**：章节栏显示「共 N 话」，chip 可用「正序 ↑ / 倒序 ↓」切换（只改显示顺序，
  按范围选话仍按真实话号），章节列表缓存 5 分钟。
- **手机直接用**：窄屏自动变单列，按钮/chip/输入框按触屏放大；任务完成后成品区
  支持单话下载、打包下载全部、在线翻页，手机上都能点。

---

## 2. 依赖

```bash
pip install fastapi uvicorn requests pillow
```

OCR 服务那边还要（`manga-ocr/requirements.txt`）：

```bash
pip install rapidocr-onnxruntime wordninja argostranslate transformers torch \
            sentencepiece python-multipart
python download_models.py         # 约 2.8GB：PP-OCRv5 + OPUS-MT + NLLB-200
```

模型是**离线推理**，下完就不再联网。`--with-vlm` 再 +1.8GB，对应界面里的「极致精度」。

---

## 3. 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `MANGA_OUT` | `./outputs` | 产物根目录，成品在 `<MANGA_OUT>/<漫画名>/中文版/` |
| `MANGA_OCR_URL` | `http://127.0.0.1:8000` | OCR 服务地址；界面里也能临时改 |
| `MANGA_BASE` | `https://manga18.club` | 站点地址。自建镜像 / 内网反代 / 本地联调都改这个 |
| `PORT` / `HOST` | `8080` / `127.0.0.1` | 监听地址（`start_web.sh` 读这两个） |
| `MANGA_TOKEN` | 空（不鉴权） | 访问口令。**挂公网必须设**，设了之后所有页面和接口都要口令 |

---

## 4. 站点被 Cloudflare 挡怎么办

#### 推荐：改用免校验的真实数据源 manga18fx（真实数据，开箱即用）

`manga18.club` 官方站有 Cloudflare 托管挑战，本机/云端都过不了。项目已适配同源的
真实站 **`manga18fx.com`**（免 Cloudflare、真实漫画数据，Secret Class 325 话等），
搜索 / 列表 / 章节 / 图片 / 下载 / 在线汉化观看全链路已验证可用。启动服务时指定即可：

```bash
MANGA_BASE=https://manga18fx.com python webapp.py --host 127.0.0.1 --port 8080
# 或 Windows: set MANGA_BASE=https://manga18fx.com && start_web.bat
```

顶栏站点灯变绿即表示真实源已连通；搜索、选话、跑任务、成品区在线翻页都能用真实数据。

#### 若坚持用官方 manga18.club

官方站会对脚本和无人值守浏览器下发人机校验，直接访问返回 `403` +
`cf-mitigated: challenge`。这不是本工具能绕、也不该绕的东西。两条正路：

1. **带 Cookie**：在真浏览器里过一次验证，从开发者工具复制整条 Cookie，
   粘到界面「设置 → Cookie」。`cf_clearance` 通常几小时有效。

   > ⚠️ **必须是 `cf_clearance`，不是随便一条 Cookie**。常见错误：把 `csrf_cookie_name=...`
   > （站点自己的 CSRF cookie）粘进来 —— 那条对 Cloudflare 无效，照样 403。
   > 正确拿法：Chrome 打开 manga18.club → 过完 "Just a moment" 验证、能看到首页后 →
   > F12 → Application → Cookies → 找 **Name = `cf_clearance`** 的那条 → 复制它的
   > `cf_clearance=<一长串值>`。**只带这条就够**（可加 `__cf_bm`），整条复制也行。
   > 注意：`cf_clearance` 与你浏览器的 **IP + User-Agent 绑定**，换网/换浏览器就失效；
   > 而且必须由**能访问真站的那台机器**过验证取得。

2. **走代理**：设置里填代理地址，让请求从已通过验证的出口走。

**代理怎么走（具体步骤）**

- 界面「③ 设置 → 代理」填一个 HTTP/HTTPS 代理地址，形如 `http://127.0.0.1:7890`
  或 `http://user:pass@host:port`。填的是**你自己的代理**，这台云服务器上没有现成出口。
  > ⚠️ **`127.0.0.1` 指服务器自己，不是你电脑**。如果你在本机开了 Clash（7890），
  > 填 `http://127.0.0.1:7890` 是让云端服务器连它自己的 7890 —— 那里没开代理，必然
  > 「连接失败」。要让服务器用上你本机的代理，必须填**服务器能访问到的地址**：
  > 本机代理开「允许局域网连接」后用你电脑的**内网/公网 IP** 替代 127.0.0.1，
  > 或用一个公网代理服务。
- 关键：代理的**出口 IP 必须没被 Cloudflare 判为机器人**。最可靠的做法是——在你
  本机浏览器打开 manga18.club 过一次人机验证，让浏览器流量走这个代理，这样该出口
  就带上了可信度；或者用住宅 IP 类代理。普通机房 IP 代理一样会被 403。
- 填好后点顶栏「重新检测」，站点灯变绿即表示代理可用；随后搜索、列表、章节、
  下载、在线预览全链路都会走这个代理。
- 代理对**所有**站点请求生效：体检、搜索、站上最新、章节、任务下载、在线预览页列表
  都已透传。命令行对应 `manga_pipeline.py ... --proxy http://127.0.0.1:7890`，
  或设环境变量 `https_proxy`（客户端会自动读取）。

> **实测结论**：在云服务器的**数据中心 IP** 上，真站必定返回 403 Turnstile 挑战，
> 有头浏览器等待 90 秒也过不了，`cf_clearance` 拿不到 —— 这个环境里**只能靠你从
> 本机浏览器过验证后把 Cookie 带进来**，或提供一个能过验证的代理出口。
> 界面顶部横幅会在真站被拦时直接给出这段指引。

> **关于「这页是缓存，没有再打站点」**：列表和章节有 10 分钟缓存，同一份凭证重复点
> 不会重复打站点。缓存键**包含 Cookie/代理指纹** —— 只要你改了凭证，缓存立即失效、
> 重新打站点，不会卡在之前无凭证时缓存的空结果上。所以「改了凭证还一直显示缓存」
> 不应该发生；若遇到，点「重新检测」刷新一次即可。

> 本地服务（`127.0.0.1:8000`）**故意不走代理**。开着全局梯子时，`127.0.0.1` 被代理
> 转发出去就再也连不上 OCR 服务了，这个坑很常见。

---

## 5. 部署形态与安全

- 默认只监听 `127.0.0.1`，**没有鉴权**。两种对外方式：
  - **自带口令**（推荐，够用）：设 `MANGA_TOKEN=xxx` 再启动，页面会先要口令。
    口令三种带法都认：`?t=xxx`、Cookie（首次带过 `?t=` 后自动种下，30 天）、
    `X-Manga-Token` 请求头。没口令的请求：页面返回 401 登录页，接口返回 401 JSON。
  - **反代加认证**：Nginx + Basic Auth / OAuth2 Proxy，适合要多人分账号的场景。

  两者都没有就直接 `--host 0.0.0.0` 暴露到公网 = 任何人可以拿你的机器去下载和跑 OCR。
- 任务是**后台线程 + 内存队列**，重启服务会中断正在跑的任务（已下载的图和
  `中文版/` 里的成品都在磁盘上，不会丢）。任务元数据落在 `outputs/.jobs.json`，
  重启后「刚才跑过什么、产物在哪」还查得到。
- 产物目录用 `_safe()` 做了路径越界检查，`/api/download?rel=` 只能读 `MANGA_OUT` 里面的文件。

---

## 6. 从公网访问（Cloudflare 隧道）

服务只监听 `127.0.0.1` 是对的，别为了「外网能开」去改成 `0.0.0.0`。用隧道把
本机端口反向穿出去，机器不暴露端口，也不用动路由器。

```bash
# 1) 设口令（不设就是裸奔，任何人都能开任务吃满 CPU）
export MANGA_TOKEN=$(python3 -c "import secrets;print(secrets.token_urlsafe(9))")

# 2) 起服务
python webapp.py --host 127.0.0.1 --port 8080

# 3) 另一终端：起隧道（临时域名，免登录）
cloudflared tunnel --url http://127.0.0.1:8080 --protocol http2
# 日志里会出现 https://xxx-xxx-xxx.trycloudflare.com
```

第一次打开 `https://xxx.trycloudflare.com/?t=<口令>`，之后浏览器记住 Cookie，
地址栏不用再带参数。

**临时隧道的三个限制**（要长期用就换命名隧道 `cloudflared tunnel create` + 自己的域名）：

1. 域名每次重启都变，旧链接立刻失效；
2. 没有 SLA，Cloudflare 限速、掐连接都正常；
3. 隧道的生命周期 = 这个进程的生命周期。**机器休眠 / 关机就断**，不是部署完就永久在线。

> 首次访问可能碰到几十秒的 `Could not resolve host` —— Cloudflare 刚建记录，
> 本地 DNS 又缓存了 NXDOMAIN。等一会儿或换个 DNS 就好，不是隧道没通。

### 长期方案：命名隧道（域名永久固定，零入站端口）

要固定域名、隐藏源站、抗休眠，用 `deploy/named-tunnel/` 下的完整方案：
Cloudflare API 自动建隧道 → 把 `clu.nickchen.dpdns.org` 改成 CNAME 指向隧道 →
服务器上跑 cloudflared 容器。**不需要开任何入站端口**。

```bash
cd deploy/named-tunnel
export CF_API_TOKEN='<带 Cloudflare Tunnel:Edit 等 4 项权限的 token>'
python3 setup_tunnel.py --dry-run   # 先审计，只读
python3 setup_tunnel.py             # 建隧道 + 只改 clu 一条 DNS 记录
bash deploy.sh                      # 起 ocr + webapp + cloudflared
```

- 旧 token（只有 `Zone:DNS:Edit`）**建不了隧道**，`/accounts` 会返回空；脚本会明确列出所需 4 项权限。
- 脚本只改 `clu` 一条记录，根域 A 记录和其余配置一概不动；重复运行幂等。
- 凭证 `cloudflared/credentials.json`（0600）已 gitignore，绝不进仓库。

完整步骤、token 申请、systemd 备选、排障见 [deploy/named-tunnel/README.md](../deploy/named-tunnel/README.md)。

---

## 7. 接口（不想用界面可以直接调）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | OCR 服务、站点、字体三项体检 |
| GET | `/api/search?q=` | 搜漫画 |
| GET | `/api/browse?page=` | 翻站点列表 |
| GET | `/api/chapters?url=` | 取章节列表 |
| POST | `/api/jobs` | 建任务 `{url,title,chapters:[1,2,3],opts:{...}}` |
| GET | `/api/jobs/{id}?since=N` | 状态 + 增量日志 |
| POST | `/api/jobs/{id}/stop` | 停（当前这页做完就停） |
| GET | `/api/jobs/{id}/files` | 成品列表 |
| GET | `/api/zip/{id}` | 把 `中文版/` 打包下载 |
| GET | `/api/download?rel=` | 下载单个 CBZ |
| GET | `/api/pages?chapter=N&title=` | 在线翻页的页列表 |

`/api/docs` 是自动生成的交互文档。

---

## 8. 部署后自检

```bash
curl -s localhost:8080/api/health          # 三项都该是绿的（站点可能红，见第 4 节）
curl -s localhost:8000/health              # OCR 服务
python manga_pipeline.py doctor            # 命令行体检
```

界面顶栏三个灯：**OCR 服务**（连不上就是没起服务）、**站点**（红=被 Cloudflare 挡，
不是网络不通）、**字体**（缺中文字体会导致嵌字出方块）。

---

## 9. 实际部署验证记录

在 Linux + 纯 CPU 环境里跑过一遍完整链路（本地镜像站当靶子，因为真站有校验）：

- OCR 服务起来后，真实漫画页 `/ocr` 识别 + 翻译正确（`I never thought it would end` → `我从没想过会结束`）
- 网页里勾 3 话 → 下载 → 识别 → 翻译 → 嵌字 → 出 3 个单话 CBZ + 1 个合集，**12 秒**跑完
- 成品在 `outputs/<漫画名>/中文版/`，界面里能单个下载、打包下载、在线翻页
- 重启服务后，历史任务的产物列表和下载链接仍然有效（`.jobs.json`）

本轮三项增强的实测（本地镜像站 + `390×844` 手机视口）：

- **分页/限频**：`/api/browse?page=1` 返回 6 本，重复点第 1 页命中缓存瞬时返回，
  第 2 页返回另一批；路径探测与列表结果均缓存，翻页间有约 1.5s 间隔。
- **章节补全/排序**：镜像站 `Long Runner` 详情页解析出 120 个 `<option>`，界面显示
  「120 话 / 声明 120」；正序首个是 `Ch 1`，倒序首个是 `Ch 120`，倒序下按范围选话
  内部话号仍正确。
- **手机成品区**：任务完成后成品列表 4 个文件、`打包下载全部`（zip 约 876KB）、
  4 个单话 `下载`（单个 CBZ 约 175KB）、`在线翻页`（页列表 + 图片接口）在手机视口下
  全部渲染正常、无溢出重叠；`/api/jobs/{id}/files`、`/api/zip/{id}`、`/api/download`、
  `/api/pages`、`/api/img` 五个接口均返回 200。
