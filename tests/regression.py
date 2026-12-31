#!/usr/bin/env python3
"""llmwiki-kb 回归基准：合成夹具库 + query→期望 citation，跑 recall@5 / MRR / 拒答正确率。

用法：
  python3 tests/regression.py            # 完整跑一遍，不达标退出码 1
  KB_REG_BACKEND=hash python3 tests/regression.py   # 强制词面后端（默认 auto）
  python3 tests/regression.py -v         # 打印每条用例明细

夹具是确定性的（固定在 tests 内生成到临时目录），不依赖任何真实知识库。
阈值：recall@5 >= 0.85，MRR >= 0.75，拒答正确率 = 1.0（防幻觉硬指标）。
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

KB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "kb.py")

# ---------------------------------------------------------------- 夹具文档
# 每个文档覆盖一个明确主题，跨主题词汇尽量隔离，制造可判定的检索任务。
FIXTURES = {
    "项目管理/风险管理流程.md": """---
title: 风险管理流程
status: active
updated: 2026-12-01
---
# 风险管理流程

高风险问题需要在 24 小时内升级到项目委员会。
中风险问题每周例会评审，低风险记录在台账即可。
升级时限：P0 故障立即响应，P1 两小时内响应。
""",
    "项目管理/站会规范.md": """---
title: 站会规范
status: active
updated: 2026-12-01
---
# 站会规范

每日站会控制在十五分钟以内，每人只讲昨天完成、今天计划、遇到的阻塞。
阻塞超过一天的项必须在站会后拉专项会议跟进。
""",
    "工程/代码评审指引.md": """---
title: 代码评审指引
status: active
updated: 2026-12-01
---
# 代码评审指引

评审关注正确性、可读性与测试覆盖。超过四百行的变更建议拆分。
评审意见分级：blocker 必须修改，suggestion 由作者决定。
""",
    "工程/部署手册.md": """---
title: 部署手册
status: active
updated: 2026-12-01
---
# 部署手册

生产部署走灰度发布：先百分之一流量观察半小时，再全量。
回滚方案：保留最近三个版本的镜像，回滚命令一键执行。
""",
    "工程/数据库备份策略.md": """---
title: 数据库备份策略
status: active
updated: 2026-12-01
---
# 数据库备份策略

全量备份每日凌晨两点执行，增量备份每六小时一次。
备份文件保留九十天，异地容灾副本每周校验一次可恢复性。
""",
    "网络/代理认证配置.md": """---
title: 代理认证配置
status: active
updated: 2026-12-01
---
# 代理认证配置

公司内网代理需要 SSO 登录认证后才能访问外网。
认证令牌有效期八小时，过期后浏览器会弹出重新登录窗口。
""",
    "网络/VPN使用说明.md": """---
title: VPN 使用说明
status: active
updated: 2026-12-01
---
# VPN 使用说明

出差时通过 VPN 接入公司内网，客户端支持自动选择最优线路。
VPN 与内网代理互斥，接入 VPN 后无需再配置代理。
""",
    "生活/健身房器械指南.md": """---
title: 健身房器械指南
status: active
updated: 2026-12-01
---
# 健身房器械指南

史密斯机适合新手深蹲，自由重量区需要先学会保护杠的摆放。
跑步机热身十分钟再进力量区，训练后拉伸五分钟。
""",
    "生活/咖啡冲煮参数.md": """---
title: 咖啡冲煮参数
status: active
updated: 2026-12-01
---
# 咖啡冲煮参数

手冲咖啡粉水比一比十五，水温九十二度，三段注水。
意式浓缩十八克粉萃三十六克液，时间二十五到三十秒。
""",
    "生活/旅行签证材料.md": """---
title: 旅行签证材料
status: deprecated
updated: 2026-06-01
---
# 旅行签证材料

申根签证需要往返机票预订单、酒店订单、银行流水与行程单。
（已过期，新版见使馆官网清单。）
""",
    "inbox/速记.txt": """临时速记：周报模板放在共享盘，周五下班前提交。
""",
}

# ---------------------------------------------------------------- 用例
# (query, 期望 citation 的文件前缀 | None 表示应拒答, 备注)
CASES = [
    # 精确词面：必须 top5 命中
    ("代理认证", "网络/代理认证配置.md", "精确词面"),
    ("SSO 登录认证", "网络/代理认证配置.md", "精确词面"),
    ("站会 十五分钟", "项目管理/站会规范.md", "精确词面"),
    ("灰度发布 回滚", "工程/部署手册.md", "精确词面"),
    ("代码评审 blocker", "工程/代码评审指引.md", "中英混合"),
    ("备份 保留 九十天", "工程/数据库备份策略.md", "精确词面"),
    ("粉水比 水温", "生活/咖啡冲煮参数.md", "精确词面"),
    ("史密斯机 深蹲", "生活/健身房器械指南.md", "精确词面"),
    ("认证令牌有效期", "网络/代理认证配置.md", "精确词面"),
    ("阻塞超过一天", "项目管理/站会规范.md", "精确词面"),
    ("意式浓缩 萃取", "生活/咖啡冲煮参数.md", "精确词面"),
    ("异地容灾副本", "工程/数据库备份策略.md", "精确词面"),
    ("最优线路", "网络/VPN使用说明.md", "精确词面"),
    ("评审意见分级", "工程/代码评审指引.md", "精确词面"),
    ("高风险 升级 时限", "项目管理/风险管理流程.md", "多词组合"),
    ("P0 故障 立即响应", "项目管理/风险管理流程.md", "多词组合"),
    ("周报模板 共享盘", "inbox/速记.txt", "txt 收录"),
    ("拉伸 五分钟", "生活/健身房器械指南.md", "精确词面"),
    # 拒答：库内完全无关（防幻觉硬指标）
    ("量子色动力学渐近自由", None, "无关拒答"),
    ("曲奇饼干的烘焙温度", None, "无关拒答"),
    ("世界杯预选赛积分榜", None, "无关拒答"),
    ("微积分中值定理证明", None, "无关拒答"),
    # 假阳性守门：只覆盖查询一半的文档不得放行
    ("高风险地区签证怎么办", None, "守门：高风险在库内但语义不搭"),
    # 生命周期：deprecated 文档默认不可见
    ("申根签证 机票预订单", None, "deprecated 默认排除"),
]

THRESHOLDS = {"recall": 0.85, "mrr": 0.75, "empty_acc": 1.0}


def main():
    verbose = "-v" in sys.argv
    # 进程内调用 kb API：模型只加载一次（CLI 每条查询一个子进程，st 后端要 ~10 分钟）
    sys.path.insert(0, os.path.dirname(KB))
    import kb as kblib

    raw = tempfile.mkdtemp(prefix="kb_reg_raw_")
    idx = tempfile.mkdtemp(prefix="kb_reg_idx_")
    try:
        for rel, content in FIXTURES.items():
            p = os.path.join(raw, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                f.write(content)
        backend = os.environ.get("KB_REG_BACKEND", "auto")
        kblib.do_build(raw, ".md,.txt", backend, reindex=True, explicit=idx, quiet=True)
        index = kblib.load_index(raw, explicit=idx)
        print(f"夹具库：{len(index['chunks'])} 块 · 后端 {index['backend']}")

        hits_n, rr_sum, total_pos = 0, 0.0, 0
        empty_ok, total_neg = 0, 0
        failures = []
        for query, expect, note in CASES:
            d = kblib.query_index(index, query, topk=5)
            if expect is None:
                total_neg += 1
                ok = d["empty"]
                empty_ok += ok
                if verbose or not ok:
                    print(f"{'✓' if ok else '✗'} [拒答] {query} ({note}) → empty={d['empty']}")
                if not ok:
                    failures.append((query, note, "应拒答却返回结果"))
                continue
            total_pos += 1
            paths = [h["path"] for h in d["hits"]]
            ok = expect in paths
            if ok:
                hits_n += 1
                rr_sum += 1.0 / (paths.index(expect) + 1)
            if verbose or not ok:
                print(f"{'✓' if ok else '✗'} [命中] {query} ({note}) → {paths[:3]}")
            if not ok:
                failures.append((query, note, f"期望 {expect}，实际 {paths[:3]}"))

        recall = hits_n / total_pos if total_pos else 1.0
        mrr = rr_sum / total_pos if total_pos else 1.0
        empty_acc = empty_ok / total_neg if total_neg else 1.0
        print(f"\n用例 {len(CASES)} 条（命中 {total_pos} / 拒答 {total_neg}）")
        print(f"recall@5 = {recall:.3f}（阈值 {THRESHOLDS['recall']}）")
        print(f"MRR      = {mrr:.3f}（阈值 {THRESHOLDS['mrr']}）")
        print(f"拒答正确率 = {empty_acc:.3f}（阈值 {THRESHOLDS['empty_acc']}）")
        passed = (recall >= THRESHOLDS["recall"] and mrr >= THRESHOLDS["mrr"]
                  and empty_acc >= THRESHOLDS["empty_acc"])
        if failures:
            print("\n失败明细：")
            for q, note, why in failures:
                print(f"  ✗ {q}（{note}）：{why}")
        print("\n结论：" + ("通过 ✓" if passed else "未通过 ✗"))
        sys.exit(0 if passed else 1)
    finally:
        shutil.rmtree(raw, ignore_errors=True)
        shutil.rmtree(idx, ignore_errors=True)


if __name__ == "__main__":
    main()
