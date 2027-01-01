# llmwiki-kb 项目记忆

## v0.3.2 文件名纳入索引（2027-01-01，本轮改动，待提交）
- 触发：用户测「我的毕业设计论文主题是什么」两阶段两路全空，但库里有《硕士毕业论文-附录(图册)》等 3 处副本（MasterEssays/Essays/个人）。根因：`search_text = topic_path + heading_path + text` **不含文件名**，而「毕业/论文」只存在于文件名；附录正文全是成本管理/IDEF 词汇 → vec cos<0.58 → st 守门双弱拒答。用户明确要求将文件名纳入索引。
- 改动（kb.py）：
  - `search_text()` 增加 `base = os.path.splitext(os.path.basename(chunk.get("path","")))[0]`，插在 topic 之后、heading 之前；BM25 词法（L782 建索引）、向量编码（L708）、守门（L997/L1097）三处同源生效。
  - `algo_version()` 探针 chunk 增加 `"path": "探针文档.md"`——否则 algo 指纹不变、vec.json 永不失效。
  - `filename_topic_match`/`lex_coverage`：保留原 40% 词面覆盖率门槛，文件名中同时命中相邻两个查询 bigram 时允许窄例外；若仅由窄例外放行，则只展示相符文件名候选，避免无关语义冠军排第一。盲目把长查询门槛降至两个 token 导致「量子色动力学渐近自由」「高风险地区签证怎么办」误放行，已回退该方案。
  - 关键教训：**同步按文件级 sha256 跳过未变更文件，改 search_text 不会让文件哈希变**——第一次改完直接 ask，7 秒就返回且仍 empty（12910 块 st 重嵌入不可能 7 秒）；必须靠 algo 指纹失效或 `--reindex` 才能触发全量重嵌入。algo 失效路径（L695-696 old_store=None → missing=全部 → 重嵌入，编码时用当前 search_text → 文件名进向量）已验证存在。
  - VERSION 0.3.1→0.3.2。
- 验证：全量重嵌入 337 文件/12910 块/50.10s；目标查询自动放宽作用域后 `个人/硕士毕业论文-附录(图册).md` 排第 1；test_two_stage、test_adaptive 全过；regression 24/24，st/hash 双后端 recall@5/MRR/拒答均为 1.000。
- 谨慎表述：现有附录表明研究涉及钢铁企业的成本管理子系统、IDEF 建模，但未见论文封面/正式题名；《CIMS与企业经营过程重构》是配套文件，不能确定它就是用户的毕业论文。
- 状态：最终 diff 已核对；待提交推送。

## v0.3.1 两阶段检索（2027-01-01，本轮改动，待提交）
- 触发：用户（m00397）「能不能先用精确词匹配，同时异步启动语义？给用户两个结果」。设计：词面先行 + 后台预编码，输出两个结果供渐进消费。
- 改动（kb.py）：
  - `_QueryVecBox`：后台线程预加载模型 + 预编码查询向量（`start/wait`，err 记录异常），仅 `--mode auto/hybrid` 且 st 后端启动。
  - `query_index` 新增 `vec_box=None, on_lex=None`：on_lex 在 BM25 就绪、未等语义前触发；vec 段 `vec_box.wait()` 替代直调 `encode_texts`。
  - `cmd_ask` 新增 `--stream`（配合 `--json`）：两行 JSONL——第 1 行 `stage=lex`（带 `elapsed`，词面置信不足时 `empty=true` hits 置空），第 2 行 `stage=fused`（`mode=lex/sem` 时单行 `stage=final`）；不加 --stream 单对象契约不变。文本模式两段 `[词面结果 · Xs]` / `[融合结果 · Ys]`。
  - 新辅助：`lex_gate_ok`（top5 探针覆盖率门槛，决定先行结果是否展示）、`stage_hits_from_lex`（与最终 hits 同构、含 MAX_HITS_PER_PATH 限块）、`print_hit`。
  - 降级统一：hybrid/auto 下任何语义编码失败（含 box.err）一律降级纯词面（原逻辑 hash 后端直接 raise）；`--mode sem` 保持报错。`emit_stage1`/最终输出处用 `getattr(args, "stream", False)` 防御（serve 路径无该属性）。
  - 作用域放宽重查不传 on_lex（阶段一只触发一次）；serve /ask 未动（SSE 留后续）。
  - `AGENTS_TEMPLATE` 工作流节加 `kb ask . "问题" --json --stream` 用法行；VERSION 0.3.0→0.3.1。
- 验证：tests/test_two_stage.py 13/13（两行契约/一致性/elapsed 单调/lex 单行 final/文本分段/口语置空/放宽仍两行/事件顺序 on_lex 先于编码完成/box 一致性/出错降级）；tests/test_adaptive.py 全过；tests/regression.py 24/24（recall@5/MRR/拒答 1.000）；真实库 st 冒烟：「我的空腹血糖是多少」词面行 0.0s 置空（gate 保守正确）、融合行 2.6s 命中 bm25_rank=1 且 vec_rank=1、scope_fallback=工作，总耗时 5.1s→3.9s。
- 已知取舍：词面门槛用 raw 分词（噪声 bigram 抬高 need），口语查询先行行常置空——保守正确但先行价值打折；不针对单题过调（16 题过拟合教训），待 query_log 数据再定。
- 同步：README（数据流图/检索细节/参数表/JSON 契约/FAQ/更新记录 0.3.1）已更新；协议文件已用新模板重渲染。

## v0.3.0 自适应检索层（2027-01-01，本轮改动，待提交）
- 触发：用户要求「代码自动适配问题类型」（m00131）→「预分析+分场景参数+语义化回答」（m00170）→「检索能力拆成模块/函数按场景搭配」（m00175）。设计：能力层原语 + 策略层 auto 默认 + 协议层决策表。
- 实测驱动（2026-12-31，16 题三模式评测 /tmp/kb_eval/results.json）：sem hit@1=81% 主力，hybrid RRF(k=60) 分数挤 0.029~0.033 会稀释单路冠军（3 道口语题从第1被挤到第2），lex 对「我的/多少」类口语冗词极脆弱，同文档限块前 8 条命中常被单文件占满。
- 改动（kb.py）：
  - 新常量 `QUERY_STOP_WORDS/_STOP_CHARS/_QUERY_STOP_RE`（查询侧停用词）、`MAX_HITS_PER_PATH=2`、`CHAMPION_MIN_OTHER_RANK=8`、`AUTO_SEM_CONF=0.60`。
  - 新函数：`query_tokens()`（只洗查询分词，不动索引与守门 raw 标定）；`classify_query(tokens, lex, ndocs)`→(w_lex,w_vec,reason)，按编号/型号词、词表内罕见比（df=0 的噪声 bigram 不参与）、全词表外判定三档权重；`adaptive_fuse()` 加权 RRF + 冠军保护（单路第1另一路排名≥8或未进池→补 0.8*w/(k+1)）；`STRATEGIES` 字典；`query_index` mode 默认 auto 编排 + 置信调制（st 后端 vec top1 cos<0.60 时 w_vec×0.5）+ hits 同文档限块，返回带 `adaptive` 元数据。
  - `cmd_ask`：自动作用域空结果→scope="" 重查一次（`scope_fallback` 记录原作用域，文本模式打「已自动放宽到全库」；显式 --path 不放宽）；serve /ask 与 argparse 默认 mode auto；`AGENTS_TEMPLATE` 加「问题预分析与检索适配」决策表（六场景×配方×回答策略）。
  - 教训：df=0 的跨字 bigram（「地卡/住了」）若计入罕见比会把口语查询误推词面 → 罕见比只在词表内 matched token 上算，全词表外单独走「口语改写偏语义」分支。
- 验证：tests/test_adaptive.py 14/14（清洗/回退/三类分类/冠军保护/限块/元数据/作用域放宽 5 断言）；tests/regression.py hash+st 双后端 recall@5/MRR/拒答全 1.000；真实库 A/B（/tmp/kb_eval/eval_ab.py，旧 v0.2.4=git HEAD:kb.py 导出到 /tmp/kb_eval/kb_old.py）：**hit@1 69%→88%、MRR 0.81→0.91、hit@3/5 94% 持平、时延 4.7→5.1s（模型加载主导）**；此前被稀释的 Q9/Q10/Q12 全部 2→1；新 hybrid（等权+清洗）75%，auto 再 +13pp。
- 已知残留：Q16「Harness」四模式均 miss——库中 Clippings（Loop/Harness Engineering 长文）被正确优先，14 行小笔记被埋，属标注问题非检索缺陷；Q6「胰岛素抵抗」rank 2 是公开长文压个人化验单（检索无文档权威度概念），待「文档权威度/personal 提升」专题。
- 同步：README（融合行/参数表/auto FAQ/作用域 FAQ/更新记录 0.3.0）已更新；真实库协议文件已用新模板重渲染（~/.cache/llmwiki/Notebook-0b1b6995de/AGENTS.md v5.0.0）。
- apply_patch 教训：相对路径解析到会话工作目录（/Users/admin/Vault/Notebook/工作）而非仓库，补丁必须用绝对路径；不相邻的两处改动必须拆独立 hunk（连续上下文要求），否则整补丁拒绝。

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
