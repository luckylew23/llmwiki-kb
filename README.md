# llmwiki-kb

轻量 llmwiki 混合检索内核：**单文件、零必需依赖、零侵入文档库**。把任意文件夹里的 Markdown / 纯文本变成可检索、可追溯、可自动同步的知识库，供人和 Agent 使用。

- **raw 只读**：索引、协议、缓存全部外置，文档库内零新增文件
- **自动定位 + 自动作用域**：在任意子目录执行 `kb ask . "问题"`，自动找到顶层库根并把当前目录设为检索范围
- **自动增量同步**：按 sha256 指纹追平变更，未变文件与向量复用，无变更零写盘
- **混合检索**：中文 bigram BM25 + 特征哈希向量，RRF(k=60) 融合，相关性守门与拒答
- **可插拔真语义**：装好 `sentence-transformers` 即切换到 `BAAI/bge-small-zh-v1.5`，命令与协议不变
- **出处可核对**：每条命中带 `[相对路径#L起始行]`、标题路径与主题路径

## 快速开始

```bash
# 1. 安装为全局命令（只需一次，写入 ~/.local/bin/kb）
python3 kb.py install

# 2. 初始化你的笔记库（仅首次；raw 目录内零新增文件）
kb init ~/Vault/Notebook

# 3. 检索：在库根或任意子目录都可以直接问
kb ask . "高风险多久升级" --status active
```

不需要 `build`：`ask` / `stats` 每次会先自动追平文件变更。需要后台常驻时可开 `kb watch ~/Vault/Notebook --interval 3`。

## Agent 接入

Agent 会话开始读一次协议即可（不需要预知目录约定）：

```bash
kb protocol .                                    # 打印协议正文
kb ask . "高风险多久升级" --status active --json  # 结构化检索
```

`--json` 输出契约：

```json
{
  "query": "高风险多久升级",
  "root": "/Users/you/Vault/Notebook",
  "scope": "项目管理/架构/2026",
  "empty": false,
  "synced": false,
  "hits": [
    {
      "citation": "[项目管理/风险管理流程.md#L8]",
      "path": "项目管理/风险管理流程.md",
      "line_start": 8,
      "line_end": 12,
      "heading_path": "风险管理流程 › 风险等级",
      "topic_path": "项目管理",
      "text": "...",
      "score": 0.0327
    }
  ]
}
```

协议约定（详见 `AGENTS.md`）：只基于 `hits` 片段作答并逐条标注出处；`empty=true` 或片段不足时回答「文档库中没有相关内容」；子目录作用域无结果时先询问是否放宽到全库；不直接修改 raw 文件。

## 命令一览

| 命令 | 作用 |
| --- | --- |
| `kb init <目录>` | 首次外部建索引 + 生成协议文件；子目录执行会自动定位顶层库根 |
| `kb ask <任意目录> "问题"` | 自动定位库根、自动作用域、自动增量同步、混合检索 |
| `kb locate <目录> [--json]` | 查看解析出的库根、索引目录、协议路径与作用域 |
| `kb protocol <目录>` | 打印协议全文 |
| `kb topics <目录>` | 查看主题目录树与各主题文档数 |
| `kb lint <目录>` | 只读体检，ERROR / WARN / INFO 分级 |
| `kb stats <目录>` | 索引统计（自动同步） |
| `kb build <目录> [--reindex] [--backend auto\|hash\|st]` | 手动重建或切换语义后端 |
| `kb watch <目录> [--interval 3]` | 可选常驻监听 |
| `kb doctor <目录>` | 环境与索引自检 |
| `kb install` | 安装为全局 `kb` 命令 |

`ask` 常用参数：`--status active`（默认排除 `deprecated` / `draft`，未标注视为有效）、`--strict-status`、`--tag`、`--path 项目管理/`、`--no-scope`、`--mode hybrid|lex|sem`、`--topk`、`--explain`、`--json`、`--no-sync`、`--verbose`。

## 主题分类与元数据

**目录即主题**，支持任意深度嵌套，不设重复的 `category` 字段：目录推导 `topic_path` 并参与加权与 `--path` 前缀过滤；`tags` 只表达跨主题横向关联；`status` / `updated` 用于生命周期与冲突裁决。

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

## 存储布局

```text
<raw 事实源>/                                # 只读，零新增
  项目管理/架构/2026/ADR-003.md
  健康/体检指标.md
  inbox/速记.txt

~/.cache/llmwiki/<库名-绝对路径指纹>/       # 独立派生目录（--index-dir / KB_INDEX_DIR 可覆盖）
  manifest.json    文件 sha256 / front matter / 块表 / 构建配置
  lex.json         BM25 倒排 + 中英 bigram 词频
  vec.json         按块 ID 缓存的哈希向量或 sentence-transformers 向量
  AGENTS.md        写作规范与问答协议
```

派生层随时可删可重建；不同库按绝对路径指纹自动隔离。写盘使用文件锁 + 临时文件原子替换，损坏锁自动回收。

## 升级到真语义向量

默认特征哈希档零依赖、离线可用，提供词面近似而非真语义理解。需要口语改写与同义词召回时：

```bash
pip install sentence-transformers
kb build ~/Vault/Notebook --reindex          # 自动切换 BAAI/bge-small-zh-v1.5
KB_EMB_MODEL=BAAI/bge-m3 kb build ~/Vault/Notebook --reindex  # 可选换模型
```

换模型/维度只重算 `vec.json`，检索命令与协议不变。本地运行模型可避免内网 SSO 代理导致的 407。

## 环境要求

Python 3.9+，仅使用标准库；macOS / Linux / Windows 路径一致。`kb.py` 单文件即可独立运行，无需安装：

```bash
python3 kb.py init ~/Vault/Notebook
python3 kb.py ask . "问题" --json
```

## 协议模板

仓库根目录的 `AGENTS.md` 是协议模板；`kb init` 会把填入实际 raw 路径与索引目录的副本生成到独立索引目录，Agent 读那一份即可。

## License

MIT
