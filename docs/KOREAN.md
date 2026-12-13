# 韩语识别与翻译调优

> 适用：`--engine local`（manga-ocr 本地服务）、`--engine ocr`（本地 RapidOCR）、
> 以及 **exe 桌面版的默认 `localmt` 引擎**。
> 如果你用的是 `--engine llm`，译文质量由所选大模型决定，往下看「追求准确率」一节。

## 先说结论

韩语链路「识别率/准确率低」通常不是同一个问题，按下面顺序排查，别一上来就换模型：

| 现象 | 真正原因 | 处理 |
|---|---|---|
| 任务报错「OCR 未就绪：内置 OCR 引擎未装」/ health 显示「待下载：korean/japan」 | 内置引擎的韩语识别模型 `korean_PP-OCRv4_rec_infer.onnx` 没下载（三个语言模型全缺） | 程序首次用会自动下载；手动：`python -c "import sys;sys.path.insert(0,'src');import manga18_ocr as m;m.ensure_rec_model('korean')"` |
| 韩文页一个字都翻不出来，日志说「没翻出来」 | NLLB 权重文件下载中断但大小正确，加载时不报错、生成永远空串 | 跑 `python src/ocr/download_models.py --force-nllb` |
| 谚文被认成乱码，或直接判成英文页 | 页眉水印「MANGA18.COM」让自动语种检测判成 en，韩文交给中英模型认 | 界面「识别语种」选韩语，或 CLI 加 `--ocr-lang ko` |
| **exe 桌面版翻韩漫全崩（乱码+译文乱），英文却正常** | auto 模式先用中英模型扫韩文页→吐拉丁乱码→`detect_lang` 判 en→不换韩文模型，死锁。错误语种还传给 NLLB 按英文编码 | **已修复**：auto 模式双模型交叉验证自动识别韩文页（见第 2.1 节）；旧 exe 需重新打包 |
| 单个长句识别崩坏成 `BY Y Io뭐o 로`，短句却正常 | 内置 PP-OCRv4 韩语模型对部分句子识别不稳；外部服务的 PP-OCRv5 韩语模型同句完全正确 | 用 manga-ocr 服务（`--engine local`，默认）而非内置引擎（`--engine ocr`），或直接上 `engine=llm` |
| 勾了「极致精度」却失败/没变准 | HQ 依赖的 `.vlvenv` + `models/vl_manga` 权重未安装，health 以前虚报可用 | health 现在如实显示，缺依赖时 `/ocr/hq` 直接返回 503；改为标准模式或 `engine=llm` |
| 气泡里的词粘在一起（`해라짜증나`） | 多行合并时直接 `"".join`，两个词拼成一个 | 已内置按标点补空格，升级即可 |
| 译文出现「船长」「待点」「没有问题」 | NLLB-600M 对敬称/语气词翻得差 | 已内置保守修正表，可编辑 `src/ocr/models/ko_terms.txt` |

> **实测对照**：同一张韩语句子图 `내일 아침에 다시 오세요.`
> 内置 PP-OCRv4 → `'BY Y Io뭐o 로'`（崩坏）；外部 manga-ocr 服务 PP-OCRv5 → 完全正确。
> 识别引擎的代差是「识别率低」的一大来源，别只盯着翻译模型。

## 1. 修复损坏的翻译模型（最常见）

`pytorch_model.bin` 断流续传后，文件大小可能是对的，中间某个分块却坏了。PyTorch 旧格式 `.bin` 是 zip 归档，可以用 CRC 校验：

```bash
python src/ocr/download_models.py --verify
# NLLB 权重校验：损坏 —— 请跑 --force-nllb

python src/ocr/download_models.py --force-nllb
# 强制重下（2.4GB），删掉坏文件从 0 开始
```

服务启动时也会跑一句 `안녕하세요.` 做自检：译文为空就直接在日志里报「权重疑似损坏」，并停止使用翻译引擎，而不是让整本书静默丢译文。

> 本次实测：工作区里两份 NLLB 权重的 zip CRC 都损坏（`archive/data/501`），
> `decoder.layer_norm` 变成全零，12 句韩语测试**全部输出空串**。重下后 12 句全部有译文。

## 2. 强制语种（识别率的关键一步）

韩漫页面常印 `MANGA18.COM / SCANLATION TEAM`，旧版采样只看顶部 1/4，
拉丁字母一占多数就判 `en`。现在改成顶部/中部/底部三处拼接采样，并把水印行
从语种证据里剔除；但**已知是韩漫时，直接指定语种最稳**：

```bash
# CLI
python manga_pipeline.py run <地址> --engine local --ocr-lang ko

# Web 界面
设置 → 本地汉化 → 识别语种 → 韩语（韩漫推荐）
```

也可以给 manga-ocr 服务设整站默认值：`OCR_LANG=ko python app.py`。
请求优先级：`?lang=ko` > `OCR_LANG` > 自动检测。

## 2.1 auto 模式的死锁与自动修复（exe 桌面版关键）

**症状**：exe 默认引擎 `localmt` 用 `ocr_lang=auto` 翻韩漫，识别是乱码、译文也乱，
但英文漫画完全正常。用户说不清哪里坏，只觉得「韩语翻得很差」。

**根因**（一个 bug 污染识别 + 翻译两层）：

1. `auto` 模式先用自带的**中英模型**扫整页（为了省一次全页扫描）；
2. 中英模型认韩文吐出拉丁乱码，实测 `내일 아침에 다시 오세요.` → `kIY IooH`；
3. `detect_lang` 按字符比例判：乱码里 6 个拉丁、0 谚文 → 判成 `en`；
4. `en` 不属于需要换模型的语种 → **韩文模型永远不被启用**，整页用错模型认完；
5. 错误的 `lang='en'` 传到翻译层，`_source_tag` 选 `eng_Latn`，NLLB 拿英文编码去翻乱码 → 垃圾中文。

这是鸡生蛋死锁：判语种靠识别结果，而识别结果对韩文本身就是错的。

**修复**（`src/manga18_ocr.py` 的 `read_lines`）：

- 靠文字特征猜乱码不可靠（乱码形态千变万化），改用**双模型交叉验证**：
  auto 模式下若第一遍置信度偏低（实测韩文乱码 ~0.59，真英文 ~0.99），且韩文模型
  已下载，就用韩文模型重扫一遍，取「认出的谚文/假名/汉字更多」的那份。
- 韩文模型认韩文页时谚文显著增多、认英文页时正常输出（实测英文页 `CHAPTER...`
  在韩文模型下 score 0.99、0 谚文），所以择优安全，英文页不受影响。
- **低置信度门控**：真英文页第一遍就高置信度，直接跳过重扫，零额外开销。
- **只在韩文模型已下载时**交叉验证，纯英文用户不会被强制下载 24MB 模型。
- 重扫失败（模型未下载/损坏）时保留第一遍结果，绝不毁掉整页。

修复后端到端实测：韩文图 `lang=ko`、采纳韩文识别；英文图 `lang=en`、零额外开销。
配套单测见 `tests/test_korean_autodetect.py`（8 项）。

> **注意**：exe 用户要拿到这个修复需重新打包 exe。新打包里只要韩文模型已下载
> （首次翻韩漫/手动切过韩语），之后 auto 就能自动识别，无需每次手动选语种。

## 3. 文本清洗做了什么

`src/ocr/ocr_multilang.py` 里两个函数：

- `normalize_korean(text)`：兼容 jamo 合成（`한국어` → `한국어`）、全角标点归一、
  逗号后补空格、连续点号收敛成 `…`。
- `join_korean_lines(parts)`：同一气泡多行的合并。上一行以标点结尾就补空格，
  下一行本身以标点开头就不补，避免 `해요 ?` 这种多出来的空格。

合成页 6 句台词的字符错误率（CER）：原始 **4.90%** → 清洗后 **3.62%**，
残余差异主要是愿意保留的标点风格差异。

## 4. 译文后处理（可编辑）

`src/ocr/ko_fix.py` 只修三类确定错误，且**必须由原文触发**：原文没有 `선배`，
译文里的「船长」绝不会被改成「前辈」（那可能是真船长）。

默认规则：

| 原文出现 | 修掉的误译 | 改为 |
|---|---|---|
| `선배` | 船长/舰长/上尉 | 前辈 |
| `잠깐만` | 待点 | 等等 |
| `괜찮아요` | 没有问题 | 没关系 |
| `그만 좀` | 放弃 | 住手 |
| `신경 쓰지 마세요` | 别担心 | 别放在心上 |

另外会去掉 beam search 造成的整句重复，以及私用区乱码字符。
想加自己的规则，新建 `src/ocr/models/ko_terms.txt`：

```text
# 每行一条：韩语原文词=误译正则=>正确译法
아저씨=大叔|老头=>大叔
오빠=哥哥大人=>哥哥
```

正则要写 Python 语法；改完重启服务生效。

## 5. 实测效果

合成韩漫页（720×1600，顶部带英文水印，6 个气泡），端到端跑本地服务：

| 项目 | 修复前 | 修复后 |
|---|---|---|
| 语种判定 | `en`（被水印带偏） | `ko` |
| 气泡数 | 7（含 1 个水印） | 6（水印已过滤） |
| 韩文识别 | 按英文模型乱认 | 6/6 逐字正确 |
| 韩译中 | 12/12 空串 | 12/12 有译文，常用语气词正确 |

翻译质量示例（`ko→zh`，离线 NLLB + 后处理）：

```text
그만 좀 해라, 짜증나.    -> 住手,我很生气
선배, 저기 좀 봐요.       -> 前辈,看看这里
잠깐만, 뭔가 이상해.      -> 等等,有点奇怪
괜찮아요, 신경 쓰지 마세요. -> 没关系
```

## 6. 追求准确率：用大模型

离线 NLLB-600M 是「能用」的基线，对敬语层次、称呼、省略主语仍然会翻错
（例如 `미안해, 늦었지?` 会译成「我很抱歉，你迟到了吗?」，主客颠倒）。
**要接近人工汉化的准确度，请用 `engine=llm`**：

```bash
python manga_pipeline.py run <地址> --engine llm \
  --llm-provider deepseek --llm-key "$MANGA_LLM_KEY" --llm-model deepseek-chat
```

或 Web 界面：引擎选「大模型」，填服务商/key/模型。韩语模式下提示词会额外加上
敬语/半语区分、称呼按关系意译（오빠/선배/아저씨）、语气词转中文音效、OCR 断行
按同一句理解等约束。本地模型（ollama / vllm / lmstudio）不用 key，配 `--llm-base` 即可。

术语一致性用 `--llm-glossary`（或界面「术语表」）固定：

```text
오세이=奥赛
김민준=金敏俊
선배=前辈
```

## 6.1 🏆 最高准确率档：VLM 识别 + 大模型翻译（不计速度/成本）

如果目标只有一个——**准确率最高**，把识别层和翻译层都换成各自最强的：

- **识别层**：漫画专用 VLM `PaddleOCR-VL-For-Manga` 逐气泡识别（不再用 RapidOCR）
- **翻译层**：大模型整页翻译 + 术语表 + 前文参考（不再用 NLLB）

```bash
# 一行命令
python manga_pipeline.py run <地址> --engine llm --llm-hq \
  --llm-provider deepseek --llm-key "$MANGA_LLM_KEY" --llm-model deepseek-chat \
  --llm-glossary terms.txt --ocr-lang ko
```

Web 界面：引擎选「大模型」→ 勾选「🏆 最高准确率：漫画 VLM 逐气泡识别 + 大模型翻译」。

**依赖准备**（一次性，脚本会自动下载权重并搭好隔离环境）：

```bash
python src/ocr/download_models.py --with-vlm   # VLM 权重 1.8GB + transformers 4.57 venv
curl http://127.0.0.1:8000/health   # hq_available=true 才算就绪
```

模型自带自定义代码（`auto_map`）要求 transformers 4.57.x，和主环境 5.x 不兼容，
所以脚本会建一个 `--system-site-packages` 的 `.vlvenv`（复用已有 torch，只覆盖
transformers 与 huggingface-hub）。该目录不进版本库。

**实测**（本机 32 核 CPU，无 GPU）：

| 环节 | 句子 | 结果 |
|---|---|---|
| 内置 PP-OCRv4 | `내일 아침에 다시 오세요.` | `'BY Y Io뭐o 로'`（崩坏） |
| 外部 PP-OCRv5 | 同句 | 完全正确 |
| 漫画 VLM（HQ） | 同句（24/28/34/40px 四种字号） | 4/4 正确，约 50~90 秒/气泡 |

> **代价**：VLM 逐气泡 CPU 推理约 50~90 秒一个气泡，一本 20 页、每页 10 气泡
> 可能要数小时。这是"只追准确率"的必然代价；有 NVIDIA GPU 时可在
> `docker-compose.gpu.yml` 里跑 GPU 镜像大幅提速。`--llm-hq` 失败时会自动
> 退回 RapidOCR + 大模型（不整章崩）。

术语表文件每行一条 `原名=译名`，见上。缓存按「VLM 原文档」单独隔离
（`hq-raw:*`），不会和普通 LLM 档串译文。

## 7. 自检清单

```bash
# 单测（23 项，不下载模型）
python -m pytest tests/test_korean.py -q

# 全量回归
python -m pytest tests/ -q

# 模型完整性
python src/ocr/download_models.py --verify

# 服务健康
curl http://127.0.0.1:8000/health
```
