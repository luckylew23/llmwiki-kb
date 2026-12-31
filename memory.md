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

## AGENTS.md 发现机制落地（2026-12-30，用户选「开关 + 生成指针」）
- 矛盾：「raw 零侵入」与「agent 从 cwd 向上找 AGENTS.md 自动发现」冲突；协议全文放索引目录，打开知识库的 agent 找不到。
- 三层：派生层协议全文（`kb protocol` 读）→ 库根 `AGENTS.md` 指针（3–5 行命令入口）→ 宿主级注入（用户级 MEMORY.md、`~/.claude/CLAUDE.md`）。
- 代码：`kb.py` 加 `SKIP_FILES={"AGENTS.md","CLAUDE.md","GEMINI.md"}`，`scan_files` 与 `file_signature` 均排除；新增 `AGENTS_ENTRY` 模板与 `write_agent_entry()`（幂等、遇到手工 AGENTS.md 跳过不覆盖）；`kb init --agent-entry` 开关默认关闭，已初始化库执行时只刷新指针、不重建索引。
- 顺带修上游小问题：`cmd_init` 的 `locate_root(given)` 未传 `--index-dir`，导致显式索引目录时误判为「未初始化」并走完整 init；已改为 `locate_root(given, args.index_dir)`。
- 验证：`/tmp/kb_entry_test.py` 15/15（含真实库生成指针后 sync 文件数 12910 不变、指针不被索引、doctor 健康），`/tmp/kb_smoke.py` 回归 16/16。
- 已在 `~/Vault/Notebook/AGENTS.md` 生成指针（用户确认后）；`~/.codex` 目录不存在，未创建 Codex 用户级配置。
- 本轮改动（kb.py / README.md）已于 `33cb49c` 提交并推送 main。

## front matter 与增量机制复盘（2026-12-30）
- **回归教训**：上一轮用 Edit 替换 `SKIP_DIRS`/`VALID_STATUS` 两行常量时，new_string 只写了 `SKIP_FILES` 等，把 `VALID_STATUS` 一并删掉 → `kb lint` 有 front matter 的文件即 `NameError`。冒烟脚本按「lint 输出分级报告」判定，未捕获该 traceback。已加回 `VALID_STATUS = {"active","draft","deprecated"}` 并重跑 smoke 16/15 + entry 15/15 通过。**改常量块/相邻行后必须 `git diff` 复核是否有被吞掉的行；冒烟断言要校验 stderr 无 Traceback，不能只判退出码。**
- 设计定性：front matter 是**控制面**（status/tag 过滤、lint、冲突裁决），不进入**数据面**检索——`search_text = topic_path + heading_path + text`，不含 meta；实测改 title 为独有词检索不到。零 front matter 也能索引/检索/引用。
- 真实库 337 文件：173 无 front matter、164 有但**全部缺 status**（151 缺 updated、10 缺 title、119 有 tags），`--status active` 默认「未标注视为有效」→ 全库通过、status 形同虚设；`--strict-status` 会把全库排除；协议里「status=active 优先 → updated 最新 → owner」无法执行。lint 538 项（ERROR 326）主要是规范与存量数据不匹配，非数据质量问题。
- 增量链实测：watch 用 (mtime_ns,size) 快筛、do_build 用 sha256 判内容；touch 会触发全量哈希但 dirty=False 不写盘。只改 meta → sha256 变 → 重新分块写入新 meta（过滤生效），向量按块 ID 复用（正文未变，正确）。删除文件靠 valid_ids 回收向量。换模型其实**无需** `--reindex`（`consistent` 检查 backend/model 已自动全量重算），协议文档说法偏保守；但 tokenize/HASH_DIM/TOPIC_BOOST 等算法版本不进缓存键，改动必须 `build --reindex`。
- 缓存键 `path#line_start` 缺陷再证：正文单行替换（行号不变）→ chunk id 不变 → 复用陈旧向量，与新正文重编码余弦仅 0.221，而 lex.json 已更新 → lex 新 / vec 旧。`--no-sync` 精确复现：制造新增文件后带 `--no-sync` 仍 synced=True（cmd_ask 未读取该参数）。
- 待落地（未实施）：lint 分级降噪（有 fm 缺字段降 WARN）、`search_text` 可选纳入 title、三 JSON 写盘无跨文件事务（save_json 仅单文件 tmp+replace 原子）。

## P0-1/P0-3 落地：内容指纹 + algo_version + --no-sync（2026-12-30，用户显性触发）
- 改动前尝试 `git -c http.version=HTTP/1.1 fetch origin main` 失败（代理 `Empty reply from server`），但本地 HEAD = origin/main = `facde36`，与上轮 API 核验一致，视为已同步。
- `chunk_fingerprint(chunk)` = `sha256(search_text(chunk))[:12]`，`_make_chunk` 的 id 改为 `路径#起始行#内容指纹`。指纹覆盖向量编码的全部输入（topic_path/heading_path/text），**不改 citation**（仍 `path#L起始行`）。只改 front matter 时指纹不变 → 向量正确复用；正文变而行号不变 → 新 ID → 旧向量回收、重算。
- `algo_version()` = `dim/boost/rrf` 常量 + 固定探针 `hash_embedding(search_text(probe))` 的 sha256 前 12 位；写入 `vec.json["algo"]`，`do_build` 的 `consistent` 同时校验 `backend`/`model`/`algo`。tokenize / hash_embedding / search_text / HASH_DIM / TOPIC_BOOST 任一变更自动全量失效，无需手工 `--reindex`。探针法优于手写字段清单：不会漏掉编码链路上的函数改动。
- `cmd_ask` 接线 `--no-sync`：`sync = {"dirty": False}`，跳过 `sync_index`；索引不存在仍走原有 `die` 提示。
- **升级兼容**：旧索引 vec.json 无 `algo` → 首次同步自动全量重算（但实测真实库在 entry 回归中已被新代码写入 algo）；未变更文件的块 ID 保持旧格式，编辑该文件后才换成含指纹 ID，平滑升级无需 `--reindex`。
- 验证：`/tmp/kb_cache_test.py` 30/30（正文改行号不变时缓存向量与新正文重编码 cos=1.0、纯 sem 不再陈旧、algo 来回切换均自动失效且跨进程一致、--no-sync 精确语义、删除回收、doctor）、smoke 16/16、entry 15/15、`py_compile`、真实库 `doctor`/`ask`/`stats` 稳定态 `synced=False`。已重装 `~/.local/bin/kb`（copy 方式）。
- README 同步更新：存储布局、检索细节表新增「缓存/同步」两行、特点、ask 参数表、性能 FAQ、--no-sync FAQ、换模型 FAQ、改文档 FAQ、已知限制 P0-1/P0-3 标注已修；P0-2（min_vec 否决 BM25）仍未修。
- 本轮改动（kb.py / README.md / memory.md）已于 `33cb49c` + `5202dd8` 提交并推送 main。


## 真实库端到端验证（2026-12-31，未提交改动 kb.py / README.md）
- 输入提示词：「用我本地知识库验证这个项目」。验证对象 = e78fc3d 之上的未提交改动（ST_REFUSE_COS=0.58 拒答门槛、HF 离线加载、hash/st 守门分流）+ 已提交的 vec.bin / serve / regression / lint --level / install 软链。
- 通过项：py_compile；tests/regression.py 24/24（recall@5 / MRR / 拒答均 1.000）；doctor/stats 健康；旧格式 vec.json（内联向量，927d6a9 生成）首次 ask 自动迁移为 ids+vec.bin，检索正常；hash 后端真实库（337 文件/12910 块）全链路：相关查询 0.72s（此前 5.3s）、无关查询正确拒答、零变更零写盘 ✓；serve /health 正常（版本 0.2.0）；~/.local/bin/kb 已是软链。
- 发现问题 1（可用性硬伤）：真实库索引 backend=st（今早 09:34 由另一沙箱会话构建，裸机无 sentence_transformers），`kb ask` 在编码查询时直接 RuntimeError 退出，且报错文案建议「改用 --backend hash」但 ask 子命令没有 --backend 参数——文案指向不存在的选项；lex 是唯一降级路径（实测可用），但用户不知道。serve 的 /ask 同样未捕获该异常直接 traceback。建议：ask 遇 st 缺失自动降级 lex 并打一行提示，或补 --backend 参数并改文案。
- 发现问题 2（覆盖缺口）：本次未提交改动的核心分支（ST_REFUSE_COS、st 离线加载、st 守门分流）在本机无法执行——无 st 环境，回归夹具也是 hash 后端；st 路径完全未验证，合入前需在装 st 的环境跑一次。
- 澄清（非回归）：commit message 里「lint 降噪」= 新增 --level/--limit 过滤参数；memory 早前列的「缺字段降 WARN」仍待落地，真实库 lint 仍为 ERROR 326 / WARN 39 / INFO 173（存量文档缺 status，按设计只报告）。
- 复测命令备忘：hash 对照索引 `kb init ~/Vault/Notebook --backend hash --index-dir /tmp/kb_real_hash_idx`（用完可删）。

## 修正落地（2026-12-31，v0.2.1，未提交）
- 针对上节问题 1：query_index 中 hybrid 遇「st 索引 + 本机缺 st」自动降级纯词面检索（vec_ranked 置空、直接取 lex_ranked，守门走 lex_weak 分支），degrade_reason 随结果返回；sem 显式报错（点名要语义不静默降级）；ask --json 契约新增 "degraded" 字段（None 表示未降级），非 json 模式 stderr 打一行 [提示]；serve /ask 请求级异常改返回 JSON {"error":...}（HTTP 500）不再 traceback；load_st_model 报错文案修正（不再指向 ask 不存在的 --backend 参数）。
- 验证：py_compile ✓、回归 24/24 ✓、真实库 st 索引 hybrid 降级返回正确 top1 且 stderr 有提示 ✓、sem 报错文案正确 ✓、serve /ask hybrid 带 degraded 字段且日志无 Traceback ✓、serve /ask sem 返回 JSON 500 ✓、hash 对照索引行为不变（degraded=None）✓。
- 上节问题 2 仍未覆盖：ST_REFUSE_COS / st 离线加载 / st 守门分流需在装 sentence-transformers 的环境复跑后方可提交。

## st 路径补验完成（2026-12-31 晚，v0.2.1 提交前）
- 补齐上节"问题 2"：本机已装 sentence-transformers 6.3.0 + bge-small-zh-v1.5（HF 缓存 ~/.cache/huggingface/hub/models--BAAI--bge-small-zh-v1.5），st 路径全量实测通过：
  - 回归 24/24（默认 auto=st；另跑 `KB_REG_BACKEND=hash` 对照也 24/24），recall@5 / MRR / 拒答均 1.000；进程内调用让耗时从 ~9 分钟降到 5 秒
  - `ST_REFUSE_COS=0.58` 守门：真实库「曲奇/世界杯/微积分」正确拒答，「代理认证/高风险多久升级」正常返回；词面支持度改看 BM25 候选（`probe = lex_ranked[:5] if lex_ranked else ranked[:3]`）
  - 离线加载：`_prefer_offline` 在首次 import sentence_transformers 前设 `HF_HUB_OFFLINE`（resolve_backend 与 load_st_model 两处），单次 ask ~3.9s（此前联网校验重试 74s）
  - 降级路径复核：模拟无 st → hybrid 降级 lex + stderr [提示] + `degraded` 字段；`--mode sem` 报错退出且文案正确
  - serve /ask 请求级异常返回 JSON 500（用户侧实现，复核通过）
- 结论：v0.2.1 可提交（merge 双方改动：降级逻辑 + ST_REFUSE_COS + 离线加载 + 双后端回归）。
