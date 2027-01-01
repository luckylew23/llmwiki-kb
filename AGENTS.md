# 文档库协议（轻量 llmwiki）v0.1.0

> 本文件由 `kb.py init` 生成于独立索引目录，**不在 raw 事实源内**；agent 会话开始先读本文件。
> raw 事实源：`<raw 目录绝对路径>`
> 派生索引：`<~/.cache/llmwiki/<库名-指纹>/ 或 --index-dir 指定路径>`

## 三层约定

| 层 | 位置 | 规则 |
| --- | --- | --- |
| raw | 事实源文件夹与 `.md` / `.txt` 等纯文本 | 唯一事实源；由人或经人 review 后修改，索引脚本只读不写 |
| derived | 上述独立索引目录（`manifest.json` / `lex.json` / `vec.json`） | 由 `kb.py` 自动生成与增量同步，不手改、不备份、不在 raw 内 |
| schema | 本文件 | 写作规范与问答协议 |

不做 LLM 编译的 wiki 层：主题分类由目录树承载，资料由自己手工整理。

## 工作流（自动增量 + 自动定位）

```bash
kb init <顶层目录>                       # 首次：外部建索引 + 生成本协议，raw 内零新增
kb ask <任意目录> "问题" --status active  # 自动向上定位库根与目录作用域，混合检索
kb ask . "问题" --json                   # Agent 结构化调用（推荐）
kb topics <root>                         # 查看主题目录树
kb lint <root>                           # 只读体检（分级）
kb watch <root>                          # 可选常驻监听
```

- `ask` / `stats` 每次先按 sha256 指纹追平变更，未变文件与向量复用，无变更零写盘。
- 在子目录执行 `kb ask . "问题"` 时，内核自动定位顶层库根，并把当前目录设为 `--path` 作用域；
  可用 `--no-scope` 或 `--path /` 放宽到全库，或 `kb locate .` 查看解析结果。
- `--status active` 默认语义为「排除 `deprecated`/`draft`，未标注视为有效」；严格匹配用 `--strict-status`。
- `--index-dir` 或 `KB_INDEX_DIR` 覆盖索引位置；`KB_EMB_MODEL` 覆盖语义模型；换模型须 `build --reindex`。

## 主题分类与写作规范

- **目录即主题**：一级目录即主题，支持任意深度嵌套；不要另设 `category` 字段，避免双源漂移。
- `tags` 只表达跨主题横向关联；`status` 控制生命周期；`heading_path` 与 `topic_path` 由路径自动推导。
- front matter 可选，零元数据也能被索引与引用；正式文档建议补最小集，sample：

```markdown
---
title:  Japan visa
summary: 单次旅游签证材料与流程
author: me
tags:
- "签证"
- "旅行"
status: active        # active | draft | deprecated
source: https://travel.com/
updated: 2026-12-20
---
```

- 一篇文档讲清一个主题，标题即问题，先结论后细节。
- 过时内容不删，标 `status: deprecated` 并写明替代文档；`inbox/` 放速记，定期整理归类。

## 问答协议（防幻觉）

1. 会话开始读本文件；检索固定执行 `kb ask <当前目录> "问题" --status active --json`，不要临时写检索代码。
2. 只基于 `hits` 中的片段作答；每个结论后标注 `[相对路径#L起始行]`。
3. `empty=true` 或片段不足时回答「文档库中没有相关内容」，禁止推测或补全。
4. 若会话已选定子目录作用域，先在该范围内检索；无结果时询问用户是否放宽到全库，并标注结果来自其他主题。
5. 冲突裁决：`status=active` 优先 → `updated` 最新 → 有明确 `owner` 的优先。
6. 不直接修改 raw 文件；只输出修改建议，由人 review 后手工入库。

## 体检项

`lint` 分级报告：ERROR（front matter 必填字段/字段非法/重复 id）、WARN（断链/重复 H1/过期）、
INFO（正式目录缺 front matter/inbox 堆积）。只报告，不改写；`inbox/` 免 front matter 检查。
