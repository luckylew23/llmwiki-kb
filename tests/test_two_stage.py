#!/usr/bin/env python3
"""v0.3.1 两阶段检索单测：词面先行结果 / 后台预编码 / --stream JSONL 契约 / 文本分段输出。

端到端用 hash 后端临时库进程内跑（box 逻辑用 monkeypatch encode_texts 模拟慢编码）。
"""
import json
import os
import shutil
import sys
import tempfile
import time
from argparse import Namespace
from contextlib import redirect_stdout
from io import StringIO

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import kb as kblib

FAILS = []


def check(name, cond, detail=""):
    print(f"{'✓' if cond else '✗'} {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


root = tempfile.mkdtemp(prefix="kb_twostage_")
idx = tempfile.mkdtemp(prefix="kb_twostage_idx_")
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

    def ask(query, **kw):
        out = StringIO()
        defaults = dict(root=os.path.join(root, "工作"), query=query, index_dir=idx,
                        topk=3, status="active", strict_status=False, tag="",
                        path="", no_scope=False, mode="auto", min_vec=None,
                        explain=False, json=True, stream=False, no_sync=True,
                        no_auto_init=False, sync_mode=None, snippet=220, verbose=False)
        defaults.update(kw)
        ns = Namespace(**defaults)
        with redirect_stdout(out):
            kblib.cmd_ask(ns)
        return out.getvalue()

    # 1. --stream（auto）：两行 JSONL，lex 先行 + fused 最终，且与单对象契约结果一致
    plain = ask("加密备份恢复", json=True)
    d_plain = json.loads(plain)
    stream = ask("加密备份恢复", json=True, stream=True)
    lines = [json.loads(l) for l in stream.strip().splitlines()]
    check("stream 两行 JSONL", len(lines) == 2 and lines[0]["stage"] == "lex"
          and lines[1]["stage"] == "fused", str([l.get("stage") for l in lines]))
    check("lex 行有先行结果且带 elapsed", lines[0]["hits"] and "elapsed" in lines[0],
          json.dumps(lines[0], ensure_ascii=False)[:200])
    check("fused 行与单对象契约一致",
          [h["citation"] for h in lines[1]["hits"]] == [h["citation"] for h in d_plain["hits"]])
    check("lex 先行早于最终（elapsed 单调）", lines[0]["elapsed"] <= lines[1]["elapsed"])

    # 2. --stream（lex 模式）：单行 stage=final，无两阶段
    s_lex = ask("加密备份恢复", json=True, stream=True, mode="lex")
    l_lex = [json.loads(l) for l in s_lex.strip().splitlines()]
    check("lex 模式 stream 单行 final", len(l_lex) == 1 and l_lex[0]["stage"] == "final",
          str(len(l_lex)))

    # 3. 默认 --json 契约不变：单对象、无 stage 键
    check("默认 json 无 stage 键", "stage" not in d_plain, str(list(d_plain)))

    # 4. 文本模式两段输出：词面结果在前、融合结果在后；lex 模式保持单段
    txt = ask("加密备份恢复", json=False)
    p1, p2 = txt.find("[词面结果"), txt.find("[融合结果")
    check("文本两段标记", 0 <= p1 < p2, f"{p1},{p2}")
    txt_lex = ask("加密备份恢复", json=False, mode="lex")
    check("lex 模式文本无分段标记", "[词面结果" not in txt_lex and "[融合结果" not in txt_lex)

    # 5. 词面门槛：口语查询词面弱 → lex 行 empty=true（等语义）
    weak = ask("它最近是不是有什么变化", json=True, stream=True)
    w1 = json.loads(weak.strip().splitlines()[0])
    check("口语查询 lex 行置空待语义", w1["stage"] == "lex" and not w1["hits"],
          json.dumps(w1, ensure_ascii=False)[:120])

    # 6. 作用域放宽 + stream：仍是两行，fused 行带 scope_fallback
    s_fb = ask("空腹血糖", json=True, stream=True)
    f1, f2 = [json.loads(l) for l in s_fb.strip().splitlines()]
    check("放宽时仍两行且 fused 带 scope_fallback",
          f2.get("scope_fallback") == "工作" and f2["hits"], str(f2.get("scope_fallback")))

    # 7. vec_box 后台预编码：词面回调先于编码完成（事件顺序），结果与非 box 一致
    real_encode = kblib.encode_texts
    try:
        events = []

        def slow_encode(texts, backend, model, is_query=False):
            time.sleep(0.3)
            events.append("encode_done")
            return real_encode(texts, backend, model, is_query=is_query)

        kblib.encode_texts = slow_encode
        box = kblib._QueryVecBox()
        box.start(index, "加密备份恢复")
        r_box = kblib.query_index(index, "加密备份恢复", topk=5, scope="工作",
                                  mode="auto", vec_box=box,
                                  on_lex=lambda ranked: events.append("on_lex"))
        check("词面回调先于编码完成", events == ["on_lex", "encode_done"], str(events))
        check("box 结果与非 box 一致",
              [h["citation"] for h in r_box["hits"]] ==
              [h["citation"] for h in kblib.query_index(
                  index, "加密备份恢复", topk=5, scope="工作", mode="auto")["hits"]])
    finally:
        kblib.encode_texts = real_encode

    # 8. box 出错降级：err 时 auto 不崩，走词面结果
    try:
        kblib.encode_texts = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("模拟缺 st"))
        box = kblib._QueryVecBox()
        box.start(index, "加密备份恢复")
        r_err = kblib.query_index(index, "加密备份恢复", topk=5, scope="工作",
                                  mode="auto", vec_box=box)
        check("box 出错降级仍有词面结果", r_err["hits"] and r_err.get("degraded"),
              str(r_err.get("degraded")))
    finally:
        kblib.encode_texts = real_encode

finally:
    shutil.rmtree(root, ignore_errors=True)
    shutil.rmtree(idx, ignore_errors=True)

print()
if FAILS:
    print(f"结论：失败 {len(FAILS)} 项 — {FAILS}")
    sys.exit(1)
print("结论：通过 ✓")
