"""规划器验收：把一组真实场景丢给路由，打印它的判断（record + queries）。

**不在 run_all 里**：它要调真实模型，人工判读（和 eval_router.py 同一个定位）。
改过 ROUTER_SYSTEM 之后跑一遍，就知道有没有变傻。

用法：
    python tools/eval_plan.py
    python tools/eval_plan.py --json          # 只输出 JSON
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from pmem import catalog, db, llm, route  # noqa: E402
from pmem.config import load  # noqa: E402

# (场景说明, 输入, 期望 record)
CASES = [
    ("让 AI 干活：分析 pdf", "分析一下这篇 pdf 文章写的是什么", False),
    ("让 AI 干活：改代码", "把 tools/run_all.py 的第三步改成输出到文件", False),
    ("让 AI 干活：跑测试", "跑一下测试看看有没有坏", False),
    ("让 AI 干活：要方法论", "帮我写个竞品分析的框架", False),
    ("纯闲聊", "这朵云还挺好看的", True),
    ("状态吐槽", "今天好累", True),
    ("讨论一份 JD", "（一份职位简介）KLA Regional Development Applications Engineer，"
                    "负责区域应用开发，要求半导体设备经验。你怎么看我合不合适", True),
    ("问一瓶酒", "Bunnahabhain 12 Year Old 怎么样", True),
    ("问一个酒店集团", "温德姆酒店是什么体系的", True),
    ("问自己的经历", "我去过高海拔地区吗", True),
]


def main(argv: list[str]) -> int:
    cfg = load()
    con = db.open_db(cfg.path("paths", "db"))
    provider = llm.build(cfg)
    cat = catalog.build(con, cfg)
    rows = []

    for label, text, want in CASES:
        d = route.decide(provider, text, [], catalogue=cat)
        rows.append({
            "场景": label,
            "输入": text[:40],
            "record": d.record,
            "期望": want,
            "对": d.record == want,
            "queries": d.queries,
            "reason": d.reason[:60],
        })

    con.close()

    if "--json" in argv:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0

    ok = sum(1 for r in rows if r["对"])
    print(f"规划器验收：{ok}/{len(rows)} 条 record 判断与期望一致\n")
    for r in rows:
        mark = "PASS" if r["对"] else "FAIL"
        qs = ", ".join(f"{q['kind']}:{q['value']}" for q in r["queries"]) or "（不查）"
        print(f"  [{mark}] {r['场景']}")
        print(f"     输入：{r['输入']}")
        print(f"     record={r['record']}（期望 {r['期望']}）  queries={qs}")
        if not r["对"] or not r["queries"]:
            print(f"     理由：{r['reason']}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
