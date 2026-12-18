# 路径 B：服务器 + cloudflared 命名隧道（公网访问的最终解）

这是之前二选一里"路径 B"的完整落地。相比临时隧道（`*.trycloudflare.com`，重启就变），命名隧道：

- **域名永久固定**：`clu.nickchen.dpdns.org`，不受休眠/重启影响
- **零入站端口**：服务器不需要开 22/80/443，只要能出网即可
- **隐藏源站 IP + 抗 DDoS**：流量走 Cloudflare 边缘
- **费用 0**：Tunnel 流量、免费 SSL、CDN 全在免费额度内

## 前提

1. 一台 7×24 在线、能出网的服务器（本机之前探测的 `81.71.157.173` 全端口不通，隧道方案正好不需要入站端口，但仍需确认机器本身在线且能出网）。
2. Docker + docker compose（跑 ocr/webapp），见 [DOCKER.md](../DOCKER.md)。
3. 一个 token，权限比之前那个只有 DNS 的 token 更大。

## 第 1 步：申请正确权限的 token

之前给的 `cfut_...` token **只有 Zone:DNS:Edit**，能看到域名、能加记录，但 `/accounts` 返回空——命名隧道是账户级资源，所以建不了。需要新建一个 token，含 **4 项权限**：

| 用途 | 权限项 | 级别 |
|---|---|---|
| 建/管隧道 | Account → Cloudflare Tunnel | Edit |
| 读账户 ID | Account → Account Settings | Read |
| 改 clu 的 DNS | Zone → DNS | Edit |
| 找 zone | Zone → Zone | Read |

创建路径：dash.cloudflare.com → 头像 → My Profile → API Tokens → Create Custom Token。
- Account Resources：`Include` → 你的账户
- Zone Resources：`Include` → Specific zone → `nickchen.dpdns.org`
- 不要用 `All accounts` / `All zones` 通配授权。

不要给 Workers、SSL、Firewall、Cache 等无关权限。详见根目录设计说明。

## 第 2 步：审计（只读，不改动）

```bash
cd deploy/named-tunnel
export CF_API_TOKEN='<新 token>'       # 只在当前 shell，别写进文件
python3 setup_tunnel.py --dry-run
```

输出会显示：当前 zone/account、隧道是否已存在、**clu 现有记录**、准备改成什么、**其他记录不读取不修改**。确认无误再往下。

## 第 3 步：建隧道 + 改 DNS

```bash
python3 setup_tunnel.py
```

它做四件事，且幂等：

1. 按名字 `manga-club` 找隧道，存在就复用，没有才新建；
2. 在 `cloudflared/` 生成 `credentials.json`（权限 0600）和 `config.yml`；
3. 把 `clu.nickchen.dpdns.org` 这条记录改成 `CNAME → <隧道ID>.cfargotunnel.com`（橙云代理）；
4. **根域 A 记录和其他任何记录一概不动**。

如果 `clu` 还是之前那条指向 `81.71.157.173` 的 A 记录，会被替换成 CNAME——这是路径 B 必需的（A 记录指不到隧道）。再次运行：已是目标 CNAME 则显示"未改动"。

产物在 `cloudflared/`，已被 `.gitignore` 忽略（含私钥，绝不进仓库）。

## 第 4 步：起服务

回到仓库根目录：

```bash
cd ../..
cp deploy/.env.example deploy/.env       # 填 MANGA_TOKEN 访问口令
export MANGA_TOKEN='<一个强口令>'
cd deploy
docker compose -f docker-compose.hub.yml up -d
docker compose -f docker-compose.hub.yml -f ../named-tunnel/docker-compose.tunnel.yml up -d
```

这会在服务器上跑三个容器：`manga-ocr`、`manga-webapp`、`manga-tunnel`。隧道容器通过 `config.yml` 连到 Cloudflare 边缘，再把请求回源到 `http://webapp:7860`。**不映射任何公网端口**。

也可用 `bash deploy/named-tunnel/deploy.sh` 把第 2~4 步一次跑完。

## 第 5 步：验证

```bash
docker ps | grep manga-           # 三个容器都在跑
curl -fsS 'https://clu.nickchen.dpdns.org/api/health?t=<口令>'
```

浏览器打开 `https://clu.nickchen.dpdns.org/?t=<口令>`。隧道容器设了 `restart: unless-stopped`，机器重启/Docker 重启后自动重连，域名不变。

## 备选：不用容器跑隧道

如果服务器上不想多跑一个容器，用 systemd 跑二进制（需先装 cloudflared）：

```bash
sudo cp cloudflared.service /etc/systemd/system/
sudo cp cloudflared/* /opt/manga-club/cloudflared/
sudo systemctl daemon-reload
sudo systemctl enable --now cloudflared
```

此时 `config.yml` 里的 `service` 要指向 `http://127.0.0.1:7860`（本机 webapp 映射出来的端口），建隧道时加 `--service http://127.0.0.1:7860`。

## 安全说明

- `CF_API_TOKEN` 只在运行时从环境变量读，脚本不打印、不落盘。
- `credentials.json` 是隧道私钥，权限 0600，已 gitignore，别外传。
- 公网站点务必设 `MANGA_TOKEN` 口令（webapp 无内建账号体系，图片代理有 SSRF 防护）。
- 如需再加一层邮箱/PIN 验证，可配 Cloudflare Access（Account → Access: Apps and Policies : Edit 权限），本方案不含。
