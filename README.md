# llmwiki-kb

轻量本地混合检索内核：**单文件、零必需依赖、零侵入文档库**。把任意文件夹里的 Markdown / 纯文本变成可检索、可追溯、可自动同步的知识库，供人和 Agent 使用。

核心思路：**词面检索（BM25）兜底 + 特征哈希/语义向量补充 + RRF 融合**，全部在标准库内离线完成；索引、协议、缓存一律外置，事实源目录只读。

```mermaid
flowchart TB
  Q["用户问题"] --> A["协议层 · AGENTS.md<br/>预分析问题类型 → 选策略与参数<br/>语义化回答：只基于 hits、逐条标注出处"]
  A -->|"mode + topk + path/scope"| S["策略层 · query_index（mode）<br/>auto：classify_query 预分析 → 定权 w_lex/w_vec<br/>st 后端置信调制（vec top1 &lt; 0.60 → 语义降权）"]
  S --> B["能力层（可独立调用的原语）<br/>query_tokens 停用词清洗 → bm25_rank<br/>encode_texts → vec_rank<br/>rrf_fuse（等权）/ adaptive_fuse（加权+冠军保护）"]
  D["derived 索引<br/>lex.json + vec.bin"] -.-> B
  B --> G["守门：覆盖率 + 余弦门槛<br/>过滤：status / tag / path"]
  G --> H["同文档限块 MAX_HITS_PER_PATH=2<br/>hits + citation + adaptive 元数据"]
  H --> A
  S -.->|"auto_scoped 空结果→全库重查一次<br/>scope_fallback 标注来源"| S
  S -.->|"query_log.jsonl（真实查询回灌评测）"| L[("查询日志")]
```

**三层职责**：

- **协议层**（schema，决策表）：agent 先按「精确字段 / 口语概念 / 个人档案 / 跨主题对比 / 验证辟谣 / 多跳推理」预分析，给参数与回答规则；检索决策权收归内核。
- **策略层**：`--mode auto`（默认）按问题类型自动搭配下面这批原语；`lex` / `sem` / `hybrid` 可显式覆盖；作用域自动放宽只在此层发生。
- **能力层**：纯函数，无 I/O、无策略，各自可独立测试与替换。

---

## 架构

### 三层模型

| 层 | 位置 | 规则 |
| --- | --- | --- |
| raw | 事实源文件夹与 `.md` / `.txt` 等纯文本 | 唯一事实源；由人或经人 review 后修改，内核只读不写 |
| derived | `~/.cache/llmwiki/<库名-绝对路径指纹>/` | 自动生成与增量同步；可删可重建；不手改、不备份、不在 raw 内 |
| schema | 索引目录内的 `AGENTS.md` | 写作规范与问答协议，Agent 会话开始先读 |

**目录即主题**，支持任意深度嵌套，不设重复的 `category` 字段：目录推导 `topic_path` 参与加权与 `--path` 前缀过滤；`tags` 只表达跨主题横向关联；`status` / `updated` 用于生命周期与冲突裁决。

### 数据流

```mermaid
flowchart LR
  A[raw<br/>md/txt] --> B[scan + sha256<br/>增量比对]
  B --> C[按标题层级分块<br/>行号对齐]
  C --> D[BM25 倒排<br/>中英 bigram]
  C --> E[向量缓存<br/>hash 1024 维 / 可选 bge]
  Q["查询<br/>query_tokens 清洗"] --> D
  Q -.->|"_QueryVecBox 后台线程<br/>预加载模型+预编码"| E
  D --> F["classify_query 定权<br/>adaptive_fuse 加权 RRF<br/>+ 冠军保护"]
  E --> F
  D -.->|"on_lex 钩子<br/>词面先行结果 ~0s"| S["--stream 第 1 行<br/>stage=lex"]
  F --> G[守门与过滤<br/>status/tag/path/余弦]
  G --> H["同文档限块<br/>hits + citation"]
  H --> T["--stream 第 2 行<br/>stage=fused"]
  H --> I[Agent 按协议作答]
  F -.-> J[("query_log.jsonl<br/>真实查询日志")]
```

### 存储布局

```text
<raw 事实源>/                                # 只读，零新增
  项目管理/架构/2026/ADR-003.md
  健康/体检指标.md
  inbox/速记.txt

~/.cache/llmwiki/<库名-绝对路径指纹>/       # --index-dir / KB_INDEX_DIR 可覆盖
  manifest.json    文件 sha256 / front matter / 块表 / 构建配置
  lex.json         BM25 倒排 + 中英 bigram 词频
  vec.json         向量元数据（backend/model/dim/algo 指纹 + 块 ID 顺序表）
  vec.bin          float32 向量行（array('f') 二进制，与 vec.json 的 ids 对齐，读取零解析）
  AGENTS.md        写作规范与问答协议
  query_log.jsonl  查询日志（问题/模式/adaptive 权重/top1/scope_fallback）
```

写盘使用文件锁 + 临时文件原子替换，损坏锁自动回收；不同库按绝对路径指纹自动隔离。

### 检索细节

| 环节 | 实现 |
| --- | --- |
| 分块 | 按 Markdown 标题层级切块，代码块不打断；过长段落按空行再拆；`line_start` 严格对齐原文件 |
| 分词 | 英文/数字整词 + 中文 bigram（单字兜底），大小写归一 |
| 词法 | BM25（k1=1.5, b=0.75）；目录主题词额外加权（TOPIC_BOOST=1.6）；**文件名基名参与索引**——文件名即主题的文档（图册类/正文不含主题词）也能按名命中 |
| 向量 | 默认 `blake2b` 符号特征哈希（1024 维、零模型）；可选 `BAAI/bge-small-zh-v1.5` |
| 融合 | 策略层：`--mode auto`（默认）由 `classify_query` 预分析定权 → `adaptive_fuse` 加权 RRF + 冠军保护；`hybrid`（等权 RRF）/`lex`/`sem` 可显式切换。查询侧停用词清洗（不动索引与守门） |
| 两阶段 | `--mode auto/hybrid` 且 st 后端：`_QueryVecBox` 后台线程预编码查询向量，与同步/BM25 并行；`on_lex` 钩子先出词面先行结果（`--stream` JSONL 或文本分段），再等语义融合出最终结果 |
| 守门 | hash 后端：top3 查询词覆盖率门槛；st 后端：词面弱且 vec top1 余弦 < `ST_REFUSE_COS`(0.58) 才拒答；`--mode sem` 另有 `--min-vec` 余弦门槛（hash 0.08 / st 0.30） |
| 过滤 | `status` / `tag` / `path` 前缀；子目录执行时自动把当前目录设为作用域 |
| 出处 | 每条命中带 `[相对路径#L起始行]`、`heading_path`、`topic_path`、两路排名 |
| 缓存 | 块 ID = `路径#起始行#内容指纹(12位)`，指纹覆盖 `search_text`（含 `topic_path`/`heading_path`/`text`/文件名基名）；`vec.json` 另存 `algo` 指纹（编码常量 + 固定探针编码结果），算法一变自动全量失效 |
| 同步 | `mtime_ns+size` 快筛（watch）→ `sha256` 判内容 → 变更文件重新分块 → 按块 ID 复用/重算向量 → `lex.json` 全量重建（doc id 为数组下标） |

> 特征哈希向量是**词面分布的随机投影**，不是语义理解；它提供词面近似召回，同义词与口语改写需切换到真语义后端。

---

## 特点

- **零侵入**：索引、协议、缓存全部外置，raw 目录内零新增文件；唯一例外是可选 `--agent-entry` 生成的 `AGENTS.md` 指针（已排除索引）。
- **零必需依赖**：Python 3.9+ 标准库即可运行；`kb.py` 单文件可独立执行，无需安装。
- **自动定位 + 自动作用域**：在任意子目录执行 `kb ask . "问题"`，自动向上找到库根并把当前目录设为检索范围。
- **自动增量同步**：sha256 追平变更，向量按「块 ID + 内容指纹」复用，算法指纹 `algo` 变更自动全量失效，无变更零写盘；`--no-sync` 可跳过同步。
- **混合检索 + 可插拔真语义**：装好 `sentence-transformers` 即切换 `BAAI/bge-small-zh-v1.5`，命令与协议不变。
- **出处可核对 / 防幻觉**：`--json` 输出结构化命中与 citation；`AGENTS.md` 协议要求只基于命中片段作答、逐条标注出处、无结果明确拒答。
- **生命周期与体检**：`status` / `tags` / `updated` 元数据；`lint` 只读分级体检（ERROR/WARN/INFO），`doctor` 自检，`topics` 查看主题树。
- **跨平台**：macOS / Linux / Windows 路径一致，索引目录可用 `--index-dir` 或环境变量覆盖。

### 边界

- 默认档是**词面检索**，不是语义检索；中文 bigram 词典、1024 维哈希存在碰撞（本库实测词表 90774 token / 1024 维）。
- 全库线性扫描：检索为 O(N·dim) 纯 Python，无 ANN 索引、无量化、无重排；随文件数线性劣化。
- 无 ANN 索引；`vec.bin` 为定长 float32 行，天然可按偏移 mmap，尚未做。
- Agent 可通过 subprocess 调用 CLI，或 `kb serve` 起的本地 HTTP 入口。

---

## 部署方式

### 环境要求

Python 3.9+，仅标准库。可选：`sentence-transformers`（真语义后端）。

### 三步部署

```bash
# 1. 安装为全局命令（只需一次，写入 ~/.local/bin/kb）
cd ~/Work/llmwiki-kb && python3 kb.py install

# 2. 初始化笔记库（仅首次；raw 目录内零新增文件）
kb init ~/Vault/Notebook

# 3. 检索：在库根或任意子目录都可以直接问
kb ask . "代理认证" --status active --json
```

不装全局命令也可直接跑单文件：

```bash
python3 kb.py init ~/Vault/Notebook
python3 kb.py ask ~/Vault/Notebook "代理认证" --json
```

不需要 `build`：`ask` / `stats` 每次会先自动追平文件变更。需要后台常驻时可开 `kb watch ~/Vault/Notebook --interval 3`。

### 可选：为其他 Agent 生成发现入口

```bash
kb init ~/Vault/Notebook --agent-entry
```

在库根生成 `AGENTS.md` 指针（3–5 行命令入口，不复制协议全文），幂等可重复执行；已初始化时只刷新指针、不重建索引。**默认关闭**以保持零侵入。该文件名已加入 `SKIP_FILES`，不会被索引；已存在同名手工文件时跳过且不覆盖。详见 FAQ 首条。

### 部署结果核对

```bash
kb doctor ~/Vault/Notebook   # 版本、后端、锁、索引、协议、健康检查
kb locate ~/Vault/Notebook   # 库根 / 索引目录 / 协议路径 / 作用域
kb stats  ~/Vault/Notebook   # 文件数、块数、后端、维度、status 分布
```

### 可选：升级到真语义向量

```bash
pip install sentence-transformers
kb build ~/Vault/Notebook --reindex          # 自动切换 BAAI/bge-small-zh-v1.5
KB_EMB_MODEL=BAAI/bge-m3 kb build ~/Vault/Notebook --reindex   # 可选换模型
```

换模型/维度只重算 `vec.json`，检索命令与协议不变。本地运行模型可避免内网 SSO 代理导致的 407。

模型下载到 HF 缓存（`~/.cache/huggingface/hub/models--BAAI--bge-small-zh-v1.5`，约 100MB）。首次下载完成后 kb 自动走离线加载（设 `HF_HUB_OFFLINE`），避免内网/被墙环境下每次查询联网校验重试白耗几十秒；单次 `kb ask` 约 4 秒（主要是 torch 加载），高频使用建议 `kb serve` 常驻。

### 环境变量与配置

| 变量 | 作用 |
| --- | --- |
| `KB_INDEX_DIR` | 覆盖索引目录（等价 `--index-dir`） |
| `KB_INDEX_ROOT` | 覆盖索引根目录（默认 `~/.cache/llmwiki`） |
| `KB_EMB_MODEL` | 覆盖语义模型名 |
| `KB_QUERY_INSTRUCTION` | 覆盖查询指令模板，含 `{q}`；设为 `none` 关闭 |

构建配置（`ext` / `backend` / `follow_links`）持久化在 `manifest.json`，`ask` 自动沿用上次配置。

### 多库 / 重装 / 升级

- 每个 raw 库按绝对路径的 sha256 指纹独立隔离，互不干扰。
- `install` 是**软链** `~/.local/bin/kb` → 仓库 `kb.py`（v0.2.0 起；软链失败时回退复制），仓库代码更新即生效，无需重装。
- 索引是纯派生层，可随时删除并 `kb init` 重建；换模型或全量重建用 `kb build <root> --reindex`。

---

## 使用说明

### 命令一览

| 命令 | 作用 |
| --- | --- |
| `kb init <目录> [--agent-entry]` | 首次外部建索引 + 生成协议文件；`--agent-entry` 额外在 raw 根生成 `AGENTS.md` 发现入口（已初始化时仅刷新指针） |
| `kb ask <任意目录> "问题"` | 自动定位库根、自动作用域、自动增量同步、混合检索 |
| `kb locate <目录> [--json]` | 查看解析出的库根、索引目录、协议路径与作用域 |
| `kb protocol <目录>` | 打印协议全文 |
| `kb topics <目录>` | 查看主题目录树与各主题文档数 |
| `kb lint <目录> [--level WARN] [--limit 100]` | 只读体检，分级 + 噪音过滤 |
| `kb hook <目录> [--force]` | 安装 Git `pre-commit`（ERROR 拦提交）与 `post-commit`（增量刷新索引）hook；已有 hook 默认跳过 |
| `kb stats <目录>` | 索引统计（自动同步） |
| `kb build <目录> [--reindex] [--backend auto\|hash\|st]` | 手动重建或切换语义后端 |
| `kb watch <目录> [--interval 3]` | 可选常驻监听 |
| `kb doctor <目录>` | 环境与索引自检 |
| `kb serve <目录> [--port 8399]` | 本地 HTTP 入口：`/ask` `/stats` `/reload` `/health` |
| `kb install` | 安装为全局 `kb` 命令（软链，仓库更新即生效） |

### 知识类型与质量门禁

`type` 是可选的元数据，帮助人和审计工具区分稳定知识、流水日志和外部资料；**不改变检索结果，不额外改写原文，也不会禁止向量缓存**。普通文件变更已经按块复用未变向量，仅重算变更块，因此不为 `log` 做特殊索引旁路。

| `type` | 适用内容 |
| --- | --- |
| `stable` | 稳定结论、规范、长期有效的正文 |
| `log` | 日期记录、检查记录、流水日志（建议填写 `updated`） |
| `reference` | 配置项、型号、摘录等可按精确词检索的资料 |
| `index` | 主题索引、目录导航 |
| `inbox` | 尚未整理的速记 |

`kb lint` 会检查非法 `type`，并对缺少 `updated` 的 active 日志给出 WARN；ERROR 退出码为 1。可显式执行 `kb hook <目录>` 安装质量门禁：提交前 `kb lint --level ERROR`，提交后用 `kb build --sync-mode meta` 增量刷新索引。已有 hook 默认不覆盖，`--force` 才覆盖，不擅自接入 Git 提交流程。

### `ask` 参数

| 参数 | 说明 |
| --- | --- |
| `--topk N` | 返回条数，默认 5 |
| `--status active` | 默认排除 `deprecated` / `draft`，未标注视为有效 |
| `--strict-status` | 严格按 status 值匹配 |
| `--tag TAG` | 按 front matter `tags` 过滤 |
| `--path 项目管理/` | 限定目录前缀（含递归子目录），覆盖自动作用域 |
| `--no-scope` | 关闭自动目录作用域，全库检索 |
| `--mode auto\|hybrid\|lex\|sem` | 检索策略：自适应（默认）/ 等权融合 / 纯词法 / 纯语义 |
| `--min-vec F` | 语义余弦门槛，0 关闭（hash 默认 0.08 / st 默认 0.30） |
| `--explain` | 打印两路召回明细 |
| `--json` | Agent 结构化输出 |
| `--stream` | 配合 `--json` 输出两行 JSONL：第 1 行 `stage=lex` 词面先行结果（约 0s 到达），第 2 行 `stage=fused` 融合最终结果（含 `elapsed`）；`--mode lex/sem` 时单行 `stage=final` |
| `--no-sync` | 跳过自动增量同步（索引须已存在；省去全库 sha256 扫描） |
| `--no-auto-init` | 关闭默认自动初始化（库根含 `.obsidian`/`.git`/AGENTS.md 指针时，未建库会自动建） |
| `--sync-mode auto\|full\|meta` | 增量同步策略；默认 auto：<2000 文件全量 sha256，≥2000 自动切 stat 预筛 |
| `--verbose` | 打印作用域与同步信息 |

### `--json` 输出契约

```json
{
  "version": "0.3.1",
  "query": "代理认证",
  "root": "/Users/admin/Vault/Notebook",
  "scope": "",
  "backend": "hash",
  "synced": false,
  "empty": false,
  "hits": [
    {
      "rank": 1,
      "citation": "[项目管理/风险管理流程.md#L8]",
      "path": "项目管理/风险管理流程.md",
      "line_start": 8,
      "line_end": 12,
      "heading_path": "风险管理流程 › 风险等级",
      "topic_path": "项目管理",
      "text": "...",
      "score": 0.0327,
      "bm25_rank": 1,
      "vec_rank": 1
    }
  ]
}
```

`synced` 表示本次是否发生了索引写盘；`empty=true` 时 `hits` 为空，Agent 应回答「文档库中没有相关内容」。

`--stream` 时输出为两行 JSONL（仅 auto/hybrid 为两行；lex/sem 单行 `stage=final`）：

```jsonl
{"stage": "lex", "elapsed": 0.0, "query": "…", "empty": false, "hits": [...]}
{"version": "0.3.2", …, "stage": "fused", "elapsed": 2.6, "hits": [...]}
```

第 1 行是词面先行结果：BM25 就绪即输出，不等待模型编码；词面置信不足（`lex_gate_ok` 未过）时 `empty=true`、`hits` 为空，表示「等语义」。Agent 读到第 1 行即可开始起草，第 2 行到达后以此为准定稿。文本模式（无 `--json`）则分两段打印 `[词面结果 · Xs]` 与 `[融合结果 · Ys]`。

### Agent 接入

Agent 会话开始读一次协议即可（不需要预知目录约定）：

```bash
kb protocol ~/Vault/Notebook
kb ask ~/Vault/Notebook "代理认证" --status active --json
```

协议约定（详见索引目录 `AGENTS.md`）：只基于 `hits` 片段作答并逐条标注出处；`empty=true` 或片段不足时回答「文档库中没有相关内容」；子目录作用域无结果时先询问是否放宽到全库；不直接修改 raw 文件；冲突裁决按 `status=active` → `updated` 最新 → 有明确 `owner` 优先。

### 引用与零幻觉规则

引用不是装饰，而是第二大脑可信度的底线：

1. 每个事实性结论后都必须有可点击出处，优先使用完整区间 `[相对路径#L起始行-L结束行]`；打开后应能在原文件中看到支持该结论的原文。
2. 引用只证明片段内容，不自动证明更强的推论。明确区分「原文明确写了」「基于多段材料归纳」「尚不能确定」；引用不支持结论时，降低措辞或撤回。
3. `empty=true` 或证据不足时明确说「文档库中没有相关内容」/「现有资料无法确定」，不得用常识、记忆或外部信息补齐。
4. 资料冲突时并列展示各版本说法及出处；若必须给建议，说明采用 `status`、`updated`、`owner` 的裁决依据。
5. 答案提交前逐条重读被引片段，做一次“结论—证据”自检；建议结构为：3–5 条已证实要点 → 待核实事项 → 可保存的笔记草稿。

### 主题分类与元数据

front matter **可选**，零元数据也能被索引和引用；正式文档建议最小集：

```markdown
---
title: 风险管理流程
summary: 风险等级与升级时限
tags: [项目管理, 风险]
status: active        # active | draft | deprecated
owner: pm
updated: 2026-12-20
---
```

默认只收录 `.md / .markdown / .txt / .text`，自动跳过隐藏目录、`.git`、`node_modules`、`__pycache__` 与符号链接目录（可用 `--ext` 扩展、`--follow-links` 开启软链跟随并带环检测）。

---

## FAQ

**Q：AGENTS.md 是不是要放知识库根目录？否则其他 agent 怎么知道如何使用？**
是，需要**分层发现**，而不是把协议全文挪进 raw：

| 层 | 位置 | 内容 | 谁读 |
| --- | --- | --- | --- |
| 派生层 | `~/.cache/llmwiki/<指纹>/AGENTS.md` | 协议全文（唯一事实源，`kb init` 生成） | `kb protocol <root>` |
| 发现入口 | `<库根>/AGENTS.md` | 3–5 行指针，指向 `kb protocol .` / `kb ask . "问题" --json` / `kb locate . --json` | cwd 在库内的 Codex / Cursor / WorkBuddy / Claude Code（从 cwd 向上找 AGENTS.md） |
| 宿主层 | 用户级 AGENTS / CLAUDE.md / 记忆 | 一行 `kb protocol ~/Vault/Notebook` | cwd 不在库内的宿主会话 |

**已落地的做法**：`kb init <root> --agent-entry` 生成发现入口（默认关闭，保持零侵入；幂等；已存在手工 `AGENTS.md` 时跳过不覆盖）；`kb.py` 的 `SKIP_FILES = {"AGENTS.md","CLAUDE.md","GEMINI.md"}` 在 `scan_files` 与 `file_signature` 中排除这些文件，避免指针被自己索引成噪声。协议全文仍只留在派生层，避免双源漂移。

其他 agent 的发现路径：库根指针（自动）→ 宿主级注入（跨 cwd 兜底）→ 显式 `kb protocol <root>` / `kb locate <root> --json`（已知 `kb` 命令时）。`AGENTS.md` 会被 Obsidian 显示为笔记、被 github-sync 同步到其他机器（clone 后自动可发现，属净收益）。Claude Code 可在库根软链 `CLAUDE.md` → `AGENTS.md`（同样已在排除名单）。

**Q：索引是 st 后端，但这台机器没装 sentence-transformers？**
v0.2.1 起 `ask` 的 hybrid 模式会自动降级为纯词面检索（等价 `--mode lex`），stderr 打一行 `[提示]`，`--json` 输出带 `"degraded"` 字段；`kb serve` 的 `/ask` 同样降级并透传该字段，请求级异常返回 JSON `{"error": ...}`（HTTP 500）而不是断连。`--mode sem` 是显式要语义，保持报错并提示安装方式（`ask` 没有 `--backend` 参数，早前报错文案已修正）。

**Q：每次问要多久？**
v0.2.0 起向量改存 `vec.bin`（float32 二进制行 + memoryview 零拷贝读取），337 文件 / 12910 块实测单次 `ask` 从 4.7s 降到约 1.0s。剩余开销主要是 `sync_index` 全量 sha256 扫描与 manifest/lex 两个 JSON 的反序列化；批量或只读场景可用 `--no-sync`，或常驻 `kb serve`（启动时加载一次，之后每请求零同步）。文件数上万仍会线性劣化，不适合大规模库。

**Q：`--no-sync` 怎么用？**
已接线。索引已存在时跳过自动同步，省去全库 sha256 扫描（约 2.35s）；代价是新改/新增文档不会被检索到。批量查询或只读场景用 `kb ask <root> "问题" --no-sync --json`，随后跑一次不带该参数的 `ask` 或 `kb build` 追平。`stats` 同样支持。

**Q：明明文档里有，为什么 `empty=true`？**
已知原因：v0.1.0 起 `min_vec` 门槛只在 `--mode sem` 生效，hybrid 不再被语义分支否决；仍出现 `empty=true` 多为守门（查询词覆盖率不达标）所致。临时排查：`--explain` 看两路召回、`--mode lex` 验证词法命中、`--min-vec 0` 关闭门槛。

**Q：`empty=false` 但结果跑题？**
v0.1.0 起守门改为「top3 最佳命中的查询词覆盖率 ≥ max(2, ⌈40%⌉)」，「高风险多久升级」类只命中一半的查询会被拒答。但守门是整体闸门不是逐条过滤：闸门放行后，top-k 内仍可能混入只靠常见词（如「怎么办」）上榜的片段。建议人工核对 `hits` 的 `text` 与 `bm25_rank`，或用 `--mode lex` + `--explain` 复核。

**Q：`--mode auto` 是怎么决策的？**
先做查询侧停用词清洗（只动查询分词，不动索引与守门标定），再由 `classify_query` 预分析问题类型：含编号/型号词，或词表内命中以罕见词面为主 → 偏 BM25（w=1.0/0.35）；词表内以常见词为主的长问句，或查询词根本不在词表（多为口语改写）→ 偏语义（w=0.45/1.0）；其余均衡（0.75/0.75）。st 后端 vec top1 余弦 < 0.60 时语义路再降权一半；融合用加权 RRF + 冠军保护（单路第 1 名若另一路看不见，补回被平均化吃掉的领先优势）。`--json` 的 `adaptive` 字段给出本次权重与理由，可解释排序依据。

**Q：作用域内没搜到，但要手动 `--no-scope` 太麻烦？**
v0.3.0 起自动放宽：子目录作用域内 `empty` 时内核自动全库重查一次，`--json` 的 `scope_fallback` 记录原作用域，文本模式打一行提示；显式 `--path` 不放宽（尊重点名意图）。

**Q：语义模型加载慢，能先看点结果吗？**
v0.3.1 起 `--mode auto/hybrid`（st 后端）走两阶段：查询向量编码进后台线程（`_QueryVecBox`），与同步、BM25 并行；词面排名就绪即通过 `on_lex` 钩子先出「词面先行结果」（`--stream` 的第 1 行 / 文本 `[词面结果]` 段），再等语义融合出最终结果。词面置信不足时先行结果置空（`empty=true`），表示这题得等语义。`--mode lex/sem` 保持单阶段。

**Q：哈希向量能理解同义词/口语改写吗？**
不能。它是词面分布的随机投影（1024 维，本库词表 90774 token，负载因子 88.6，碰撞高），实测口语改写查询会把无关片段拉进 top3。要语义召回请 `pip install sentence-transformers && kb build <root> --reindex`。

**Q：切了语义模型后命令要改吗？**
不用。`ask` 的协议、参数、输出契约都不变。切后端/换模型时 `consistent` 检查（`backend`/`model`/`algo`）会自动让旧 `vec.json` 失效并全量重算，无需手工 `--reindex`；`--reindex` 现在只用于强制全量重建或校验。同理，修改 `tokenize` / `HASH_DIM` / `TOPIC_BOOST` 等算法常量后 `algo` 指纹变化，缓存也会自动失效。

**Q：索引在哪？移动/重命名知识库会怎样？**
索引目录按 raw **绝对路径**的指纹隔离（`kb locate` 可查）。移动库后需对新路径重新 `kb init`；旧索引可留可删。用 `--index-dir` / `KB_INDEX_DIR` 可固定位置。

**Q：能同时管多个知识库吗？**
能，各库路径指纹不同、索引独立。用 `kb ask <某库内任意目录> ...` 自动定位，无需切换配置。

**Q：Windows 能用吗？**
能。`install` 在 Windows 生成 `~/.local/bin/kb.cmd`；路径与锁逻辑跨平台一致。需把该目录加入 PATH。

**Q：内网代理 / 407 怎么办？**
默认 hash 后端完全离线、零下载。只有启用 `sentence-transformers` 才需下载模型；在本地跑模型可规避内网 SSO 代理认证问题。

**Q：改了文档要不要手动 build？**
不用。`ask` / `stats` 每次自动按 sha256 追平变更；块 ID 含内容指纹，内容变而行号不变也会重算向量。`watch` 只是可选常驻监听。旧索引（v5.0.0 格式）可平滑升级：未变更文件的块 ID 保持旧格式，一旦编辑即换成含指纹的新 ID，无需 `--reindex`。

**Q：索引坏了/想清空？**
删掉索引目录（`kb locate` 给出的 `index_dir`）后重新 `kb init` 即可，raw 不受影响。

**Q：方案评估结论在哪？**
`~/Vault/Notebook/artifacts/llmwiki-kb-方案评估.md`（完整性 / 有效性 / 易用性实测与改进优先级）。

---

## 更新记录（0.3.2）

- **文件名纳入索引**：`search_text` 新增文件名基名（去扩展名），BM25 词法、向量编码、块内容指纹三处同时生效——文件名即主题的文档（图册类、正文不含主题词的图片型文档）可按名命中。真实库例：《硕士毕业论文-附录(图册)》此前正文只有成本管理/IDEF 词汇，查「毕业设计论文」永远拒答，现在可命中。
- **`algo` 指纹覆盖文件名**：探针 chunk 增加 `path` 字段，`search_text` 逻辑变更会自动失效旧 `vec.json` 并全量重嵌入，无需手工 `--reindex`。
- **守门保守例外**：保留原 40% 词面覆盖率；仅当文件名中有两个相邻的查询主题 bigram 时，允许该文件名候选通过。若整体词面覆盖率仍不足，只展示满足文件名例外的候选，不把无关语义结果一起放行。st/hash 双后端拒答回归均为 1.000。
- 升级注意：从 0.3.1 升级后首次 `ask`/`sync` 会因 algo 指纹变化自动全量重嵌入（st 后端数分钟）；文件级 sha256 未变的文件也因块指纹变化全部重算。

## 更新记录（0.3.1）

- **两阶段检索（词面先行 + 异步语义）**：`--mode auto/hybrid` 且 st 后端时，`_QueryVecBox` 后台线程预加载模型并预编码查询向量，与同步、BM25 并行；`on_lex` 钩子在词面排名就绪时先出结果。真实库实测总耗时 5.1s → 3.9s。
- **`--stream`（配合 `--json`）**：两行 JSONL——第 1 行 `stage=lex` 词面先行结果（含 `elapsed`，词面置信不足时 `empty=true`），第 2 行 `stage=fused` 融合最终结果；`--mode lex/sem` 输出单行 `stage=final`。不加 `--stream` 时原单对象契约不变。文本模式分两段打印 `[词面结果]` / `[融合结果]`。
- **词面置信门槛 `lex_gate_ok`**：先行结果只在词面信号足够时才展示，避免口语查询被 BM25 的噪声命中误导。
- **降级统一**：hybrid/auto 下任何语义编码失败（含 box 出错）一律降级纯词面，`--mode sem` 保持报错。

## 更新记录（0.3.0）

- **检索能力分层**：BM25 词面（`bm25_rank`）/ 向量语义（`vec_rank`）/ 等权 RRF（`rrf_fuse`）/ 加权 RRF + 冠军保护（`adaptive_fuse`）/ 同文档限块（`MAX_HITS_PER_PATH=2`）拆成独立原语，由策略层按问题类型选择与组合（`STRATEGIES`）。
- **`--mode auto`（新默认）**：`query_tokens` 查询侧停用词清洗 + `classify_query` 预分析定权 + 语义置信调制（vec top1 < 0.60 时 w_vec×0.5）。真实库 16 题 A/B：hit@1 69%→88%，MRR 0.81→0.91，hit@3/5 持平 94%，回归用例全满分。
- **作用域自动放宽**：自动作用域内无结果时全库重查，`scope_fallback` 记录原作用域；显式 `--path` 不放宽。
- **协议 v0.3.0**：新增「问题预分析与检索适配」决策表（六场景 × 参数配方 × 语义化回答规则），agent 侧二次适配与内核 auto 策略互补。

## 更新记录（0.2.4）

- **自适应增量同步**：文件数 < 2000 走全量 sha256（精确）；≥ 2000 自动切 `meta` 预筛——先比 `mtime_ns+size`，只对变化候选算 sha256，未变文件不读不哈希。无需用户调参；`--sync-mode auto|full|meta` 可强制。touch 不改内容会刷新 stat 记录但不重建索引。
- **性能修复**：增量复用时按路径归并旧块表（原为逐文件扫全量块表 O(N²)），337 文件库单次同步 1.4s → 0.06s。

## 更新记录（0.2.3）

- **默认自动初始化（零开关）**：`ask` 未找到已建库时，自动向上找库根——优先带 kb 指针（AGENTS.md/CLAUDE.md 含入口标记）的目录，其次含 `.obsidian` 或 `.git` 的 vault 边界——就地建库后继续查询。用户和 agent 都不需要任何 flag / 环境变量；`--no-auto-init` 可关闭。找不到库根标记则维持报错，不会把任意目录误建成库；索引被删同样自愈。

## 更新记录（0.2.2）

- **`ask --auto-init`**：库未初始化（或索引被删）时，从当前目录向上找带 kb 指针（AGENTS.md/CLAUDE.md 含入口标记）的目录，自动建库后继续查询；找不到指针则维持报错、不会乱建库。实现「agent 首次打开库目录即可用、删缓存自愈」，用户零手动初始化。

## 更新记录（0.2.1）

- **st 后端守门**：bge 余弦分布被压缩（实测无关 0.28~0.58 / 相关 0.62~0.84），原 `min_vec=0.30` 形同虚设；hybrid 改「词面覆盖率弱 且 vec top1 < `ST_REFUSE_COS`(0.58)」才拒答，词法支持度改看 BM25 候选（不受融合顺序影响）。
- **离线加载**：模型已缓存时自动设 `HF_HUB_OFFLINE`/`TRANSFORMERS_OFFLINE`（须在 import 前），修复内网/被墙环境每次查询联网校验重试导致单次 ask 从 4s 飙到 70s 的问题。
- **回归基准提速**：改进程内调用，9 分钟 → 5 秒。

## 已知限制与改进路线

基于 2026-12-30 实测（337 文件 / 12896 块）确认：

**P0 正确性**
1. ~~向量缓存键为「路径#行号」，内容变而行号不变时复用旧向量~~ **已修**：块 ID 改为 `路径#起始行#内容指纹`，`vec.json` 增加 `algo` 算法指纹自动失效缓存；`/tmp/kb_cache_test.py` 30/30 验证（正文改行号不变时向量与新正文重编码余弦 1.0）。
2. ~~`min_vec` 门槛在 hybrid 下能否决 BM25 结果~~ **已修（v0.1.0）**：门槛只在 `--mode sem` 生效，hybrid 下 BM25 兜底结果不再被语义分支否决。
3. ~~`--no-sync` 未接线~~ **已修**：`cmd_ask` 按参数跳过 `sync_index`，索引不存在时给出原有报错。

**P1 有效性**
4. ~~hash 后端下 RRF 两路等权，语义分支常为噪声~~ **已修（v0.1.0）**：hash 后端 vec 分支 RRF 降权 0.3（`HASH_VEC_WEIGHT`），st 真语义后端保持等权；实测「代理认证」hybrid top3 恢复为 BM25 #1/#2/#3，不再被 vec 噪声顶替。
5. ~~守门太粗，存在假阳性~~ **已修（v0.1.0）**：守门改查询词覆盖率（top3 最佳命中须覆盖 ≥ max(2, ⌈40%⌉) 个查询 token）；注意闸门是整体放行，top-k 内仍可能有低质片段，根治需重排（见下）。
6. ~~建回归基准~~ **已修（v0.2.0/0.2.1）**：`tests/regression.py` 24 条用例（18 命中 / 6 拒答守门），进程内调用 API（模型只加载一次，hash/st 双后端各跑一遍，`KB_REG_BACKEND=hash` 切换），固定阈值 recall@5 / MRR / 拒答正确率，不达标退出码 1。
7. ~~索引改二进制存储~~ **已修（v0.2.0）**：`vec.json` 内联浮点改 `vec.bin`（标准库 `array('f')` 定长行），读取 memoryview 零拷贝；旧格式自动迁移，单次 ask 4.7s → 1.0s。manifest/lex 仍为 JSON（约 19MB），是下一步优化对象。

**P2 易用性**
8. ~~AGENTS.md 可发现性~~ 已解决（`--agent-entry` + `SKIP_FILES` + 宿主级注入，见 FAQ）。v0.2.0 继续落地：~~`install` 改软链~~ 已改；~~HTTP 入口~~ 已加 `kb serve`（`/ask` `/stats` `/reload` `/health`）；~~lint 噪音治理~~ 已加 `--level`/`--limit`；剩余：manifest/lex 增量写盘、MCP 协议入口、status/updated 元数据普及。

---

## License

MIT
