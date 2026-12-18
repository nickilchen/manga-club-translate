# 魔塔 ModelScope 创空间部署（含持久化）

魔塔创空间的免费实例重启后，**只有 `/mnt/workspace` 目录的数据会保留**，容器里其它写入（包括 `/app`、`/data`、`/models`）全部清空。本项目通过 `src/manga_persist.py` 自动把产物和模型重定向到持久化盘，无需手工改代码。

## 一、持久化是怎么做到的

`webapp.py` 在导入任何 `manga18_*` 引擎之前先 `import manga_persist`。这个模块：

1. 检测 `/mnt/workspace` 是否存在且可写；
2. 存在（即魔塔环境）时，把下列环境变量强制重定向到 `/mnt/workspace/manga/` 下并建好目录：
   | 环境变量 | 持久化位置 | 内容 |
   |---|---|---|
   | `MANGA_OUT` | `manga/outputs` | 翻译产物、`.jobs.json`、`.reader_progress.json` |
   | `MANGA_OCR_MODELS` | `manga/models` | RapidOCR 识别模型 |
   | `MANGA_TRANSLATE_MODELS` | `manga/models/nllb` | NLLB 离线翻译模型 |
   | `MANGA_V3_MODEL_DIR` | `manga/models/v3` | v3.2 整页流水线模型 |
   | `OLLAMA_MODELS` | `manga/ollama/models` | 同容器内 Ollama 模型（用到时） |
3. 本地运行没有 `/mnt/workspace` 时自动跳过，行为和原来完全一样。

> 之所以能"强制覆盖"，是因为魔塔场景唯一目标就是全量持久化；这会把 Dockerfile 里硬编码的 `/data/outputs`、`/models` 等非持久路径顶掉。需要关掉时设 `MANGA_PERSIST=0`。

### 可调环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `MANGA_PERSIST` | 开启 | 设 `0`/`false`/`no`/`off` 关闭重定向 |
| `MANGA_PERSIST_ROOT` | `/mnt/workspace` | 持久化根；一般不用改 |
| `MANGA_PERSIST_SUB` | `manga` | 根下的子目录名；设空则直接用根 |

## 二、两种方式部署

### 方式 A：Docker 创空间（推荐，功能最全）

根目录 `Dockerfile` 会被魔塔自动识别，入口即 `webapp.py`、端口 7860。创建创空间时选 **Dockerfile 自建**，把仓库推上去即可。

- 镜像是 all-in-one：Web 控制台 + reader + 8 引擎 + v3.2 流水线 + RapidOCR / NLLB / torch / onnxruntime 全都在内。
- GPU 免费实例记得在创空间配置里开显卡；CPU 实例会自动降级 CPU。
- 构建上下文用根目录 `.dockerignore`，模型不进镜像，首次翻译时自动下载到持久化盘。

### 方式 B：普通 Python 创空间

若用 Python 运行时，启动命令指向 `src/webapp.py` 即可：

```bash
python src/webapp.py --host 0.0.0.0 --port 7860
```

需保证 `requirements-all.txt`（或最小 web 依赖 fastapi/uvicorn/requests）已安装。`manga_persist.py` 与 `webapp.py` 同目录，会被一起找到。

> 普通 Python 创空间不一定有 GPU/CUDA 依赖，v3 与 NLLB 的 GPU 加速会退化为 CPU，功能可用但更慢。

## 三、口令与公网暴露

创空间一旦公开，任何人都能开任务。务必设访问口令：

- 创空间环境变量里加 `MANGA_TOKEN=你的口令`；
- 之后所有接口/页面要带 `?t=口令`（Cookie、请求头 `X-Manga-Token` 也认）；
- `https://<你的空间>.api.inference.wiki/api/health?t=口令` 用于探活。

## 四、验证持久化是否生效

1. 看启动日志，出现：
   ```
   [manga-persist] 已启用，数据与模型保存在 /mnt/workspace/manga（重启后保留）
   ```
2. 打开 `/api/health?t=口令`，检查 `ocr.model_dir`、`mt.model_dir`、`v3.model_dir` 都以 `/mnt/workspace/manga/` 开头。
3. 跑一个翻译任务，确认 `/mnt/workspace/manga/outputs/` 下出现产物和 `.jobs.json`。
4. 重启创空间，再次打开 reader，阅读进度（`.reader_progress.json`）应仍在。

## 五、模型首次下载

镜像不含模型。首次识别/翻译时会自动下载，落点就是上面的持久化目录，重启不丢。也可手动触发：

```bash
# 容器内执行（v3 必需三件约 73MB）
python manga_v3.py download core
```

OCR 的 korean/japan、NLLB 会在首次用到时自动下载。魔塔 `/mnt/workspace` 数据盘约 100G，足够放全量模型。

下载源可在「模型下载」弹窗里选 **HF / 魔塔国际 / 魔塔国内 / 智能**，也可用环境变量 `MANGA_MODEL_SOURCE` 指定，详见 [docs/MODEL_SOURCES.md](MODEL_SOURCES.md)。默认「智能」：OCR/NLLB 走魔塔国内、v3 走 HF。

## 六、本地自测

无需魔塔环境也能验证重定向逻辑（用临时目录模拟持久化盘）：

```bash
python -m pytest tests/test_manga_persist.py -v
```

5 个用例覆盖：魔塔重定向 / 自定义子目录 / 本地跳过 / 显式关闭 / 导入顺序回归保护。
