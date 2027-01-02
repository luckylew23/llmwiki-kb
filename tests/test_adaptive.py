#!/usr/bin/env python3
"""v0.3.0 自适应检索单测：查询清洗 / 预分析 / 加权融合与冠军保护 / 同文档限块 / 作用域自动放宽。

进程内调用 kb API（模型与索引只加载一次）；端到端部分用 hash 后端临时库，秒级完成。
"""
import json
import os
import shutil
import sys
import tempfile
from argparse import Namespace
from io import StringIO
from contextlib import redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import kb as kblib

FAILS = []


def check(name, cond, detail=""):
    print(f"{'✓' if cond else '✗'} {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


# 1. query_tokens：口语冗词只从查询侧清洗，索引分词不受影响
t = kblib.query_tokens("我的空腹血糖是多少")
check("清洗掉 我的/是多少", "多少" not in t and {"空腹", "腹血", "血糖"} <= set(t), str(t))
t2 = kblib.query_tokens("怎么办")
check("全停用词回退原始分词", len(t2) > 0, str(t2))
check("原始 tokenize 不受影响", "多少" in kblib.tokenize("我的空腹血糖是多少"))

# 2. classify_query：编号/罕见词面 → 偏词面；常见词长句 → 偏语义
fake_common = {"postings": {tok: list(range(20)) for tok in ("企业", "业落", "落地", "卡住")}}
w = kblib.classify_query("设备编号 5kcyd7832 在哪", fake_common, 10000)
check("含编号词偏词面", w[0] == 1.0 and w[2].startswith("含编号"), str(w))
w = kblib.classify_query("企业落地卡住了为什么", fake_common, 10000)
check("常见词长句偏语义", w[1] == 1.0, str(w))
w = kblib.classify_query("二甲双胍和非诺贝特",
                         {"postings": {t: [(0, 1)] for t in
                                       ("二甲", "甲双", "双胍", "胍和", "和非", "非诺", "诺贝", "贝特")}},
                         10000)
check("罕见词面偏词面", w[0] == 1.0, str(w))

# 3. adaptive_fuse 冠军保护：单路第 1 不被另一路的平庸双命中反超
fused = kblib.adaptive_fuse([(0, 9.0)], [(1, 0.9), (2, 0.8), (3, 0.7)], 1.0, 1.0)
check("冠军保护：单路第1保持首位", fused[0][0] == 0, str(fused[:3]))

# 4. 端到端（hash 后端临时库）：同文档限块 + 作用域自动放宽 + 显式 --path 不放宽
root = tempfile.mkdtemp(prefix="kb_adaptive_")
idx = tempfile.mkdtemp(prefix="kb_adaptive_idx_")
try:
    os.makedirs(os.path.join(root, ".obsidian"))
    os.makedirs(os.path.join(root, "工作"))
    os.makedirs(os.path.join(root, "个人"))
    with open(os.path.join(root, "工作", "deep.md"), "w", encoding="utf-8") as f:
        f.write("# 深度文档\n\n" + "\n\n".join(
            f"## 第{n}节\n\n" + "加密备份恢复流程说明。" * 180 for n in range(1, 6)))
    with open(os.path.join(root, "个人", "report.md"), "w", encoding="utf-8") as f:
        f.write("# 血糖复查\n\n空腹血糖 8.1 需要复查。\n")
    kblib.do_build(root, ".md", "hash", reindex=True, explicit=idx, quiet=True)
    index = kblib.load_index(root, explicit=idx)

    r = kblib.query_index(index, "加密备份", topk=5, scope="工作", mode="auto")
    paths = [h["path"] for h in r["hits"]]
    check("同文档限块 ≤2", paths.count("工作/deep.md") <= kblib.MAX_HITS_PER_PATH, str(paths))
    check("auto 返回 adaptive 元数据", r.get("adaptive") is not None, str(r.get("adaptive")))

    # 文件名是主题但正文没有该词时：既可召回，也不能放行无关文档。
    filename_chunk = {"path": "个人/硕士毕业论文-附录(图册).md",
                      "heading_path": "附录一", "topic_path": "个人", "text": "成本管理功能树"}
    distractor = {"path": "Clippings/学习地铁图.md", "heading_path": "",
                  "topic_path": "Clippings", "text": "模型基础知识"}
    small_chunks = [filename_chunk, distractor]
    filename_lex = kblib.build_lex(small_chunks)
    q = "我的毕业设计论文主题是什么"
    check("文件名纳入 search_text", "硕士毕业论文" in kblib.search_text(filename_chunk))
    best, need, weak = kblib.lex_coverage(q, small_chunks, [(0, 10.0)], filename_lex)
    check("文件名主题词窄例外放行", not weak and best < need, f"{best}/{need}")
    check("无关文件名不触发例外", not kblib.filename_topic_match(q, distractor))
    check("单词文件名不触发例外", not kblib.filename_topic_match(
        "高风险地区签证怎么办", {"path": "项目管理/风险管理流程.md"}))

    def ask(query, **kw):
        out = StringIO()
        defaults = dict(root=os.path.join(root, "工作"), query=query, index_dir=idx,
                        topk=3, status="active", strict_status=False, tag="",
                        path="", no_scope=False, mode="auto", min_vec=None,
                        explain=False, json=True, no_sync=True, no_auto_init=False,
                        sync_mode=None, snippet=220, verbose=False)
        defaults.update(kw)
        ns = Namespace(**defaults)
        with redirect_stdout(out):
            kblib.cmd_ask(ns)
        return json.loads(out.getvalue())

    d = ask("空腹血糖")
    check("作用域自动放宽触发", d.get("scope_fallback") == "工作" and not d["empty"],
          f"fallback={d.get('scope_fallback')} empty={d['empty']}")
    check("放宽后命中个人文档", any(h["path"] == "个人/report.md" for h in d["hits"]),
          str([h["path"] for h in d["hits"]]))
    check("JSON 输出 adaptive 字段", d.get("adaptive") is not None, str(d.get("adaptive")))

    d = ask("量子色动力学渐近自由", path="个人")
    check("显式 --path 无结果不放宽", d["empty"] is True and d.get("scope_fallback") is None,
          f"fallback={d.get('scope_fallback')} empty={d['empty']}")

    d = ask("空腹血糖", no_scope=True)
    check("--no-scope 直接全库不记 fallback", d.get("scope_fallback") is None
          and any(h["path"] == "个人/report.md" for h in d["hits"]),
          f"fallback={d.get('scope_fallback')}")

    # 精确配置/编号查询：验证文件名纳入后仍由词面路主导，避免语义漂移。
    with open(os.path.join(root, "个人", "CarMDX.md"), "w", encoding="utf-8") as f:
        f.write("---\ntitle: CarMDX\nstatus: active\ntype: reference\nupdated: 2027-01-01\n---\n\n机油：0w20。车架号：5KCYD7832HB300972。\n")
    kblib.do_build(root, ".md", "hash", explicit=idx, quiet=True)
    x = kblib.load_index(root, idx)
    exact = kblib.query_index(x, "车架号 5KCYD7832HB300972", topk=3, scope="个人", mode="auto")
    check("精确配置查询命中 reference", exact["hits"] and exact["hits"][0]["path"] == "个人/CarMDX.md",
          str([h["path"] for h in exact["hits"]]))
finally:
    shutil.rmtree(root, ignore_errors=True)
    shutil.rmtree(idx, ignore_errors=True)

print()
print("结论：" + ("通过 ✓" if not FAILS else f"失败 {len(FAILS)} 项 ✗: {FAILS}"))
sys.exit(0 if not FAILS else 1)
