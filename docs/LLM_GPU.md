# 大模型与 GPU

这份文档讲两件事：**怎么让翻译质量上一个台阶（大模型）**，以及**怎么让它跑得快（GPU）**。
两件事可以分开用：只用大模型不配 GPU 也能跑；只配 GPU 不用大模型也有收益（OCR/NLLB 更快）。

---

## 1. 三条翻译路线

| 引擎 | 识别 | 翻译 | 联网 | 质量 | 速度（CPU / GPU） | 成本 |
|---|---|---|---|---|---|---|
| `localmt` | RapidOCR | NLLB-600M（本机） | 否 | 及格：能看懂，偶有生硬 | 2~4 秒/条 / 0.3~0.6 秒/条 | 0 |
| **`llm`** | RapidOCR | **大模型（云端或本机）** | 云端要，本机不要 | **好**：口语化、人称一致 | 取决于服务；本机 7B 约 1~2 秒/页 | 云端几分钱/话；本机 0 |
| `vision` | 大模型看图 | 同一个模型 | 是 | 好，但框位靠模型猜 | 3~10 秒/页 | 贵 5~10 倍（按图计费） |

**推荐**：日常用 `llm`（本地识别 + 大模型翻译）。识别交给专门的 OCR，框位准、便宜；
翻译交给语言模型，句子顺。`vision` 只在「OCR 完全认不出（艺术字/手写）」时兜底。

---

## 2. 快速上手

### 2.1 界面（3 步）

1. 打开控制台 → 「③ 设置」→ 引擎选 **大模型翻译（本地识别 + LLM）**
2. 服务商选 **DeepSeek**（或任意一个），填 API Key
3. 点 **测试连接** → 显示「✓ 连通」就可以开始汉化了

服务商预设会自动填好接口地址和模型名；选「自定义」则三个框都手填。
Key 只存在浏览器内存里，**不写进产物目录、不落盘**，关掉页面即失效。

### 2.2 命令行

```bash
# DeepSeek
python manga_pipeline.py run <漫画地址> --chapters 1-5 \
  --engine llm --llm-provider deepseek --llm-key sk-xxxx

# 本机 Ollama（不花钱、不联网）
python manga_pipeline.py run <漫画地址> --chapters 1-5 \
  --engine llm --llm-provider ollama

# 带术语表（人名统一）
python manga_pipeline.py run <漫画地址> --engine llm \
  --llm-provider deepseek --llm-key sk-xxx \
  --llm-glossary "Alice=爱丽丝
Black Dragon=黑龙"
```

### 2.3 环境变量（适合 Docker）

```bash
MANGA_LLM_PROVIDER=deepseek
MANGA_LLM_KEY=sk-xxxx
MANGA_LLM_MODEL=deepseek-chat          # 可覆盖预设
MANGA_LLM_BASE=https://api.deepseek.com/v1
MANGA_LLM_GLOSSARY=/data/glossary.txt  # 也可以是文件路径
```

---

## 3. 服务商怎么选

| 服务商 | 预设模型 | 特点 | 适合 |
|---|---|---|---|
| `deepseek` | deepseek-chat | 中文自然、便宜、国内直连 | **首选**，批量汉化 |
| `qwen` | qwen-plus | 阿里云，稳定，有免费额度 | 企业/国内部署 |
| `zhipu` | glm-4-plus | 中文好，有免费档 | 备选 |
| `moonshot` | moonshot-v1-8k | 长上下文 | 长条漫整章一起翻 |
| `siliconflow` | Qwen2.5-72B | 聚合开源模型，有免费额度 | 想试大模型又不想花钱 |
| `openrouter` | 任意 | 一个 Key 调所有模型 | 对比模型效果 |
| `openai` | gpt-4o-mini | 稳定，国内需代理 | 海外/有代理 |
| `gemini` | gemini-2.0-flash | 便宜、快 | 海外 |
| `ollama` / `vllm` / `lmstudio` | 本机模型 | **不花钱、不联网、数据不出门** | 有 GPU、量大 |

> 价格随时变，别记数字：**一话 30 页 × 20 条 ≈ 600 条 ≈ 3~4 万 token**，
> 按主流国产模型的价格是「几分钱一话」的量级。真正贵的是 `vision`（按图算）。

---

## 4. 本机大模型（配合 GPU）

### 4.1 显存需求（4bit 量化）

| 模型 | 显存 | 翻译质量 | 速度（4090） |
|---|---|---|---|
| Qwen2.5-7B-Instruct | ~6 GB | 好，日常够用 | 60~80 token/s |
| Qwen2.5-14B-Instruct | ~10 GB | 更好，长句更稳 | 35~50 token/s |
| Qwen2.5-32B-Instruct | ~20 GB | 接近云端 | 15~25 token/s |
| DeepSeek-V2-Lite / GLM-4-9B | 8~12 GB | 好 | 40~60 token/s |

### 4.2 Ollama（最省事）

```bash
# 宿主机
curl -fsSL https://ollama.com/install.sh | sh
ollama pull qwen2.5:7b
ollama serve                      # 默认 127.0.0.1:11434

# 验证（应返回模型列表）
curl -s http://127.0.0.1:11434/v1/models | head
```

控制台里服务商选 **Ollama（本机）**，地址 `http://127.0.0.1:11434/v1`，Key 留空。

### 4.3 vLLM（吞吐最高，适合批量）

```bash
pip install vllm
python -m vllm.entrypoints.openai.api_server \
  --model Qwen/Qwen2.5-7B-Instruct \
  --served-model-name qwen2.5-7b \
  --gpu-memory-utilization 0.85 \
  --max-model-len 8192 \
  --port 8000
```

服务商选 **vLLM**，地址 `http://127.0.0.1:8000/v1`，模型填 `qwen2.5-7b`。

> 并发建议：vLLM 可以把「翻译并发」开到 6~8；Ollama 默认串行，保持 1~2，
> 否则请求会排队，看起来像卡住。

### 4.4 Docker 一起起

```bash
docker compose -f deploy/docker-compose.gpu.yml --profile llm up -d
docker exec -it manga-ollama ollama pull qwen2.5:7b
```

然后在 `.env` 里加：

```bash
MANGA_LLM_PROVIDER=ollama
MANGA_LLM_BASE=http://ollama:11434/v1
```

---

## 5. GPU 加速（OCR / NLLB）

### 5.1 一句话原理

OCR 和 NLLB 都跑在 **onnxruntime** 上。`pip install onnxruntime` 是 CPU 版，
**装了也认不出显卡**；要换成 `onnxruntime-gpu`：

```bash
pip uninstall -y onnxruntime
pip install onnxruntime-gpu
```

版本对齐（最容易翻车的地方）：

| onnxruntime-gpu | CUDA | cuDNN | 驱动最低 |
|---|---|---|---|
| 1.17 ~ 1.19 | 12.x | 8.x | 525 |
| 1.20+ | 12.x | 9.x | 525 |

```bash
# 验证：应看到 CUDAExecutionProvider 在列表里
python -c "import onnxruntime as o;print(o.get_available_providers())"
# 本项目自检
python src/manga_gpu.py
```

### 5.2 性能预期（量级，随卡型浮动）

| 任务 | CPU（8 核） | RTX 3060 | RTX 4090 |
|---|---|---|---|
| OCR 一页（RapidOCR） | 1.5~3 s | 0.5~0.8 s | 0.2~0.4 s |
| NLLB 一条气泡 | 2~4 s | 0.8~1.2 s | 0.3~0.6 s |
| 7B 模型一页（20 条） | 跑不动 | 3~5 s | 1~2 s |

一本 50 话 × 25 页的漫画：CPU 约 6~10 小时；单卡 4090 + 大模型约 40~70 分钟。

### 5.3 开关

```bash
MANGA_DEVICE=auto     # 默认：有卡就用
MANGA_DEVICE=cpu      # 强制 CPU（排障用）
MANGA_GPU_ID=1        # 多卡选卡
MANGA_NLLB_GPU_MEM_MB=2048   # NLLB 显存上限，共享卡时留余量
```

界面右上角有 GPU 灯：

- 灰 `CPU`：没有卡，正常
- 黄 `GPU 未启用`：有卡但 onnxruntime 是 CPU 版 → 按 5.1 换包
- 绿 `GPU`：已启用

### 5.4 Docker

```bash
docker compose -f deploy/docker-compose.gpu.yml up -d --build
docker exec manga-webapp python -c "import manga_gpu;print(manga_gpu.describe())"
```

需要宿主机装 `nvidia-container-toolkit`；`docker run --gpus all nvidia/cuda:12.1.1-base-ubuntu22.04 nvidia-smi` 能出卡才算就绪。

---

## 6. 参数怎么调

| 参数 | 默认 | 作用 | 什么时候改 |
|---|---|---|---|
| 每批条数 | 24 | 一次请求翻多少条 | 长条漫一页 60 条时调到 40；被限流调到 12 |
| 前文参考 | 8 | 带多少条上一页译文 | 人名混乱时调到 16；想省钱调到 0 |
| 温度 | 0.3 | 越低越稳定 | 0.1~0.3 适合翻译，别超过 0.5 |
| 术语表 | 空 | 强制译名 | 有固定人名/专有名词就填 |
| 翻译并发 | 3 | 同时几页 | 云端 3~4；vLLM 6~8；Ollama 1~2 |

术语表格式（每行一条，`=`、`->`、`：` 都认）：

```
Alice=爱丽丝
Black Dragon=黑龙
# 井号开头是注释
```

---

## 7. 排障

| 现象 | 原因 | 处理 |
|---|---|---|
| `HTTP 401` | Key 错/过期/没开通 | 重新复制 Key；确认服务商选对 |
| `HTTP 404` | base 少了 `/v1`，或模型名错 | DeepSeek 用 `https://api.deepseek.com/v1`；智谱用 `/api/paas/v4` |
| `HTTP 429` | 限流 | 并发降到 1~2，批量降到 12 |
| `连不上 127.0.0.1:11434` | Ollama 没启动 | `ollama serve`；Docker 里地址是 `http://ollama:11434/v1` |
| `该服务不支持 JSON 模式` | 部分本地框架不认 `response_format` | 已自动降级重试，可忽略 |
| GPU 灯是黄的 | onnxruntime 是 CPU 版 | 按 5.1 换 `onnxruntime-gpu` |
| `CUDA EP 加载失败 / cuDNN 版本` | CUDA/cuDNN 与 ORT 不匹配 | 换匹配版本，或用 GPU Docker 镜像 |
| 翻译结果串行/错位 | 模型没按序号返回 | 本项目会按序号对齐并单条补翻；持续出现就换模型 |
| 中文人名前后不一致 | 上下文不够 | 填术语表 + 前文参考调到 16 |

日志里会打每次请求的 token 用量（`大模型：N 次请求 / M 条 / token 输入 … 输出 …`），
成本异常先看这一行。

---

## 8. 安全

- **Key 不落盘**：界面填的 Key 只随任务提交，不写进 `outputs/`；命令行/env 方式自己注意 shell history。
- **公网部署必须设 `MANGA_TOKEN`**：阅读器的图片代理是「服务端替你取 URL」，
  没口令等于给别人一个免费代理（虽然已做 SSRF 防护，仍不建议裸奔）。
- **本机模型最安全**：数据不出机器，适合不想把漫画内容发给云端的人。
