# llmwiki-kb 项目记忆

## 部署记录（2026-12-30）
- 源：`https://github.com/luckylew23/llmwiki-kb.git` → `~/Work/llmwiki-kb`，main `c6911b1`（v5.0.0 混合检索内核）。
- 部署：`python3 kb.py install` → `~/.local/bin/kb`（copy 方式，升级后需重新 install）；`kb init ~/Vault/Notebook`。
- 索引：`~/.cache/llmwiki/Notebook-0b1b6995de/`（337 文件 / 12896 块 / hash 后端 / 1024 维），raw 库零新增文件。
- 验证：`kb doctor` / `kb stats` / `kb ask` 全通过；`sentence-transformers` 未安装，走零依赖哈希后端。

## 坑与修复（已随 2026-12-30 提交推送）
- 问题：WorkBuddy 沙箱禁止 `rmdir`/`os.rmdir`（返回 EISDIR / Operation not permitted），上游 `index_lock` 用目录 `.lock` + `os.rmdir` 释放，导致锁永不释放，所有命令报「索引正被其他进程占用」。
- 修复：`kb.py` 的 `index_lock`/`_reap_stale_lock`/`cmd_doctor` 改用单文件 `.index.lock`（`os.open(O_CREAT|O_EXCL)` + `os.remove`），可跨沙箱/Windows/网络文件系统，已验证通过。
- 残留：首次 init 留下的空目录 `~/.cache/llmwiki/Notebook-0b1b6995de/.lock` 在沙箱内无法删除，无功能影响；在普通终端 `rmdir` 即可清理。
- 注意：改动已于 2026-12-30 经用户显性触发提交并推送到 main；`install` 是 copy 方式，仓库代码更新后需重新 `python3 kb.py install` 才会同步 `~/.local/bin/kb`。
- macOS 文件系统大小写不敏感：仓库已有 `AGENTS.md`（协议模板），请勿再创建小写 `agents.md` 覆盖它，项目记忆统一写本文件。

## 方案评估复盘（2026-12-30）
- 目标：参考 llmwiki 架构做轻量本地混合检索，哈希 BM25 兜底 + 哈希/向量混合。GitHub 账号下与 llmwiki 相关仓库只有 `llmwiki-kb`，无独立主项目，评估以本仓库实现为准。
- 方法：全量代码审阅 + 真实库 10 组查询实测 + 隔离临时库 `/tmp/kb_eval_raw` 增量同步实测 + 性能分解。完整报告：`~/Vault/Notebook/artifacts/llmwiki-kb-方案评估.md`。
- 结论：架构/命令/协议齐全（完整性），精确词面检索与拒答有效、口语改写弱（有效性），三步部署易但 5.3s/次（易用性）。
- **走了弯路的关键点 1**：向量缓存键是「路径#行号」，内容改而行号不变时复用旧向量 → 增量同步后 lex 新 / vec 旧，两路不一致；隔离库复现「改文件后 --mode lex 命中、hybrid 因 min_vec 拒答」。修法：缓存键加内容 sha256。
- **关键点 2**：`min_vec` 门槛在 hybrid 下能一票否决 BM25 结果，与「BM25 兜底」目标冲突；hash 后端 RRF 等权下语义分支常为噪声（实测 hybrid 有时劣于纯 lex），无关查询最大余弦 0.378 远超门槛 0.08，真正拒答靠词面 bigram 守门。
- **关键点 3**：`--no-sync` 在 cli 定义但 cmd_ask 未读取；每次 ask 5.2–5.4s = 同步扫描 2.35s + 反序列化 95MB JSON 2.02s + 纯 Python 点积 0.5s。
- 定量基线：90774 token / 1024 维（负载因子 88.6）；337 文件 12896 块；12896 块 status 全未标注；vec.json 71.8MB。
- README 已重写为「架构 / 特点 / 部署方式 / 使用说明 / FAQ / 已知限制与路线」，FAQ 明确回答 AGENTS.md 可发现性（推荐 C 宿主注入 + A 最小指针，A 需把 AGENTS.md 加入 scan_files 排除名单，否则自我索引成噪声）；未擅自改动 raw 根目录。

## 提交前冒烟（2026-12-30，16/16 通过）
- 脚本 `/tmp/kb_smoke.py`：py_compile、install 与仓库一致、doctor/locate/stats/topics/lint/protocol、ask --json 契约、隔离库 init、并发 build 无死锁且无残留 `.index.lock`、无变更零写盘、新增文件自动同步、raw 零新增。
- **lint 有 ERROR 时按设计 `sys.exit(1)`**（本库 539 项：ERROR 327 / WARN 39 / INFO 173，来自已有文档缺 front matter 字段），不是回归；测试按「输出分级报告」判定可用。
- 副作用记录：评估报告写在 `~/Vault/Notebook/artifacts/` 会被 kb 自动索引，实测已成为「代理认证」查询 top1；如需排除，把 `artifacts` 加入 `SKIP_DIRS` 或给文档加 `status: draft`。

