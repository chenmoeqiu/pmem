"""验收：提示词组装（结构，不看措辞，不看模型输出）。

判断的是 docs/REQUIREMENTS.md 第 4 节那张形状表，不是"模型答得好不好"。

1. 块顺序固定：口径 → 关于我 → 最近这段对话 → 相关历史 → 现在 → 用户这句话
2. 没有 profile.md 时，【关于我】整块不出现（不留空壳）
3. 有 profile.md 时，它的原文**逐字**出现在【关于我】里（不概括、不改写）
4. 检索命中的每一条都带时间和消息编号（能点回原话）
5. 基础口径里没有笼统限制句（"只依据""全部记忆来自""都要用到"）
6. 基础口径里必须有"可能相关/也可能无关"这种解放性措辞（反向对照）
7. 组装函数**不接受**调用方传历史（签名为证）
8. 两个入口（chat.preview 与 ports.build_context）产出完全一致
9. 热段超预算时留下显式痕迹（不是静默丢弃）

用法：python tools/smoke_assembly.py
"""

from __future__ import annotations

import inspect
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from pmem import chat, clock, db, llm, ports, prompt, route, search, store  # noqa: E402
from pmem.config import load  # noqa: E402


def main() -> int:
    cfg = load()
    tmp = cfg.path("paths", "db").parent / "_assembly_smoke.db"
    for p in (tmp, Path(str(tmp) + "-wal"), Path(str(tmp) + "-shm")):
        p.unlink(missing_ok=True)
    con = db.open_db(tmp, force=True)
    results: list[tuple[str, bool, str]] = []

    provider = llm.OfflineProvider()

    # 造一点可检索的内容，让【相关历史】真的出现
    conv = store.upsert_conversation(con, source="live", source_id="asm-smoke",
                                     title="组装验收", started_at=clock.now_utc_iso(),
                                     time_precision="message")
    # 刻意放到 3 天前：热窗之外才走检索（热窗内的东西本来就不该重复检索）
    old_ts = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    for t in ("我上次说那台相机是 ZV-E10", "后来改主意了，先不买"):
        store.add_message(con, conversation_id=conv, role="user", origin="user",
                          content=t, created_at=old_ts,
                          time_precision="message", source="live")

    sess = chat.ChatSession(con, cfg, provider)
    sess.conversation_id = conv
    g = sess.preview("上次那台 ZV-E10 相机怎么样")

    msgs = g["messages"]
    contents = [m["content"] for m in msgs]
    heads = [c.split("\n", 1)[0] for c in contents]

    # 1. 顺序
    order = [h for h in heads if h in (prompt.BLOCK_PROFILE, prompt.BLOCK_HOT,
                                       prompt.BLOCK_HITS, prompt.BLOCK_NOW)]
    expect_order = [b for b in (prompt.BLOCK_PROFILE, prompt.BLOCK_HOT,
                                prompt.BLOCK_HITS, prompt.BLOCK_NOW) if b in order]
    results.append(("块顺序固定", order == expect_order and msgs[-1]["role"] == "user",
                    " → ".join(order)))

    # 2. 没画像 → 不出现
    results.append(("没有画像时不出现【关于我】", prompt.BLOCK_PROFILE not in heads,
                    f"profile_file={cfg.get('chat', 'profile_file')}"))

    # 3 + 4. 有画像 → 逐字出现；命中带 id
    mark = "组装验收标记：偏好手冲咖啡"
    cfg.data["chat"]["profile_file"] = "_assembly_profile.md"
    (cfg.root / "_assembly_profile.md").write_text(mark + "\n", encoding="utf-8")
    try:
        g2 = sess.preview("上次那台 ZV-E10 相机怎么样")
        msgs2 = g2["messages"]
        profile_block = next((m["content"] for m in msgs2
                              if m["content"].startswith(prompt.BLOCK_PROFILE)), "")
        results.append(("画像原文逐字出现", mark in profile_block,
                        profile_block.replace("\n", " ")[:48]))
        hits_block = next((m["content"] for m in msgs2
                           if m["content"].startswith(prompt.BLOCK_HITS)), "")
        has_id = "#" in hits_block and "ZV-E10" in hits_block
        results.append(("命中带消息编号", has_id, hits_block[:60].replace("\n", " ")))
    finally:
        (cfg.root / "_assembly_profile.md").unlink(missing_ok=True)

    # 5 + 6. 口径：不能有笼统限制句，但要有解放性措辞
    cage = [w for w in ("只依据", "全部记忆来自", "都要用到", "只能依据") if w in prompt.BASE]
    results.append(("口径里没有笼统限制句", not cage, f"命中：{cage or '无'}"))
    free = ("可能相关" in prompt.BASE) and ("也可能无关" in prompt.BASE)
    results.append(("口径允许材料无关", free, "含'可能相关/也可能无关'" if free else "缺")) 

    # 7. 签名里没有 history / messages 参数
    params = set(inspect.signature(prompt.build_turn_messages).parameters)
    bad = params & {"history", "messages", "context", "past"}
    results.append(("组装函数不收历史", not bad, f"参数={sorted(params)}"))

    # 8. 两个入口一致
    pv = ports.build_context(con, cfg, provider, "上次那台 ZV-E10 相机怎么样")
    # 只比结构（块的首行），不比正文：正文里的【现在】带秒级时间，两次调用必然会差
    heads_a = [c.split("\n", 1)[0] for c in contents]
    heads_b = [m["content"].split("\n", 1)[0] for m in pv["messages"]]
    results.append(("两个入口产出一致", heads_a == heads_b,
                    f"chat={heads_a} / ports={heads_b}"))

    # 9. 热段超预算留痕
    for i in range(40):
        store.add_message(con, conversation_id=conv, role="user", origin="user",
                          content=("这一条很长很长。" * 30) + f"#{i}",
                          created_at=clock.now_utc_iso(), time_precision="message",
                          source="live")
    cfg_small = load()
    cfg_small.data["chat"]["hot_max_tokens"] = 200
    g3 = chat.ChatSession(con, cfg_small, provider)
    g3.conversation_id = conv
    hot_text = g3.preview("随便说点什么")["hot_text"]
    results.append(("热段超预算留痕", "只带了最近" in hot_text,
                    hot_text.split("\n", 1)[0][:40]))


    # ---- 10~12. 时间范围与维度扩展（"2026-03-05 那天" 与 "温德姆" 两类问题） ----
    day1 = "2026-03-05T02:00:00.000Z"
    day2 = "2026-02-01T02:00:00.000Z"
    c_old = store.upsert_conversation(con, source="live", source_id="asm-day",
                                      title="三月那天", started_at=day1,
                                      time_precision="message")
    m_day = store.add_message(con, conversation_id=c_old, role="user", origin="user",
                              content="那天在丙市看设备，参数记在本子上",
                              created_at=day1, time_precision="message", source="live")
    c_feb = store.upsert_conversation(con, source="live", source_id="asm-feb",
                                      title="二月那次", started_at=day2,
                                      time_precision="message")
    store.add_message(con, conversation_id=c_feb, role="user", origin="user",
                      content="那天在丁市开会，只待了半天",
                      created_at=day2, time_precision="message", source="live")

    since_iso, until_iso = route.parse_time_range("2026-03-05 那天我干了什么", 8.0)
    by_day = search.search(con, cfg, "那天", limit=10, since=since_iso, until=until_iso)
    texts = " ".join(r["content"] for r in by_day)
    results.append(("按日期范围取到当天记录",
                    "丙市" in texts and "丁市" not in texts,
                    f"命中 {len(by_day)} 条；窗口 {since_iso} ~ {until_iso}"))

    # 维度扩展：给二月那场挂一个"主题"标签，然后按维度取
    con.execute("INSERT OR IGNORE INTO tags(name, kind, state, created_at, dimension) "
                "VALUES ('旅行', 'value', 'approved', ?, '主题')",
                (clock.now_utc_iso(),))
    tag_id = con.execute("SELECT id FROM tags WHERE name = '旅行'").fetchone()["id"]
    seg = con.execute("INSERT INTO segments(conversation_id, start_seq, end_seq, title, "
                      "state, created_at) VALUES (?, 1, 1, '二月那趟', 'active', ?)",
                      (c_feb, clock.now_utc_iso()))
    con.execute("INSERT INTO segment_tags(segment_id, tag_id, created_at) VALUES (?, ?, ?)",
                (seg.lastrowid, tag_id, clock.now_utc_iso()))
    con.commit()
    by_dim = search.search_by_dimension(con, cfg, "主题", limit=5)
    dim_text = " ".join(r["content"] for r in by_dim)
    results.append(("按维度取到同类记录（不问过去也能取）",
                    "丁市" in dim_text, f"命中 {len(by_dim)} 条"))

    # 反向对照：时间窗之外的记录不该被那天取到
    only_day = search.search(con, cfg, "丙市", limit=10,
                             since=day2, until=day2)
    results.append(("反向对照：别的时间窗取不到这条",
                    all("丙市" not in r["content"] for r in only_day),
                    f"二月的窗里命中 {len(only_day)} 条"))

    # 13. 凌晨 00:00–07:59 本地时间星期几必须按本地时区算（不能按 UTC）
    early_utc = datetime(2026, 11, 29, 18, 0, 0, tzinfo=timezone.utc)  # 北京时间 2026-11-30 02:00 周一
    tline = prompt.current_time_line(8, now=early_utc)
    results.append(("凌晨本地星期几不按 UTC 错算", "2026-11-30 02:00:00（周一" in tline, tline))

    # 14. work 任务热窗隔离：即使热窗有最近消息，work 也不注入【最近这段对话】
    g_work = sess.preview("帮我把这段 python 代码改成异步")
    results.append(("work 域不注入闲聊热窗",
                    g_work["decision"].domain == "work" and g_work["hot_text"] == "",
                    f"domain={g_work['decision'].domain} hot={len(g_work['hot_text'])}字"))

    con.close()
    for p in (tmp, Path(str(tmp) + "-wal"), Path(str(tmp) + "-shm")):
        p.unlink(missing_ok=True)

    width = max(len(r[0]) for r in results)
    ok_all = True
    print("组装验收：提示词形状\n")
    for name, ok, detail in results:
        if not ok:
            ok_all = False
        print(f"  [{'PASS' if ok else 'FAIL'}] {name.ljust(width)}  {detail}")
    print()
    print("全部通过" if ok_all else "存在失败项")
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
