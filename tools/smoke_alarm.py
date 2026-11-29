"""验收：闹钟（常驻定时整理）。

验证的是「缺的那块补上了没有」——不是整理逻辑（那是 smoke_tag 的活），
而是**触发**：到点会跑、同一天不重复、没有模型不乱盖章、关掉就真不跑。

1. 到点之前不动（返回原因里带"还没到点"）
2. 到点之后该跑
3. 跑完盖章（记下本地日期）
4. 同一天不会跑第二遍
5. 第二天到点会再跑
6. 没有可用模型时不盖章（下一轮还能重试）
7. `[cold] auto = false` 时，到点也不跑（反向对照）
8. 真跑一班：把转冷会话切段并打标，段数增加
9. `serve --once` 在队列空时不炸
10. `auto=false` + `nightly=true`（常驻推荐配置）时仍然会跑

用法：python tools/smoke_alarm.py
"""

from __future__ import annotations

import json as _json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from pmem import alarm, clock, db, store  # noqa: E402
from pmem.config import load  # noqa: E402


class _StubProvider:
    """只实现 tag_batch：整理一班只需要它。"""
    name = "stub"

    def tag_batch(self, messages, *, max_tokens=900):
        return (_json.dumps({"segments": [
            {"from": 1, "to": max(1, len(messages)), "title": "夜间整理", "reason": "",
             "tags": [{"dim": "主题", "name": "工作"}]}]}, ensure_ascii=False),
            {"model": "stub", "tokens_in": 0, "tokens_out": 0})


class _Offline:
    name = "offline"

    def tag_batch(self, *a, **k):
        return "{}", {"model": "offline", "tokens_in": 0, "tokens_out": 0}


def main() -> int:
    cfg = load()
    tmp = cfg.path("paths", "db").parent / "_alarm_smoke.db"
    for p in (tmp, Path(str(tmp) + "-wal"), Path(str(tmp) + "-shm")):
        p.unlink(missing_ok=True)

    con = db.open_db(tmp, force=True)
    results: list[tuple[str, bool, str]] = []

    # 时间轴（本地时区）：
    #   昨天 23:00 一场旧会话 → 今天 01:00 睡下 → 今天 04:00 起来说一句
    # 这样 04:00 那条就是"当前清醒段"的起点，昨天那场在边界之前 = 已转冷。
    tz = timezone(timedelta(hours=float(cfg.get("runtime", "utc_offset_hours", default=8))))
    today2 = datetime.now(tz).replace(hour=2, minute=0, second=0, microsecond=0)
    before = today2.astimezone(timezone.utc)            # 02:00，还没到 03:30
    after = (today2 + timedelta(hours=2)).astimezone(timezone.utc)   # 04:00
    last_night = (today2 - timedelta(hours=5)).astimezone(timezone.utc)  # 昨天 21:00，隔 7h 才算睡了一觉

    conv = store.upsert_conversation(con, source="live", source_id="alarm-smoke",
                                     title="闹钟验收", started_at=last_night.isoformat(),
                                     time_precision="message")
    for t in ("明天去趟丙市看设备", "好的，回来再对一遍参数"):
        store.add_message(con, conversation_id=conv, role="user", origin="user",
                          content=t, created_at=last_night.isoformat(),
                          time_precision="message", source="live")

    # 今天 04:00 的新会话：它的第一条就是边界
    conv2 = store.upsert_conversation(con, source="live", source_id="alarm-smoke-2",
                                      title="今天的会话", started_at=after.isoformat(),
                                      time_precision="message")
    store.add_message(con, conversation_id=conv2, role="user", origin="user",
                      content="早上好，昨晚那台设备参数我又看了一遍",
                      created_at=after.isoformat(), time_precision="message",
                      source="live")

    ok, why = alarm.is_due(con, cfg, now=before)
    results.append(("到点之前不动", not ok and "还没到点" in why, why))

    ok, why = alarm.is_due(con, cfg, now=after)
    results.append(("到点之后该跑", ok, why))

    # 没有可用模型：不盖章
    r = alarm.tick(con, cfg, _Offline(), now=after)
    day_now = alarm.now_local(cfg, after).strftime("%Y-%m-%d")
    skipped = bool(r.get("skipped")) and alarm._last_day(con) is None
    results.append(("没有模型时不盖章", skipped, str(r.get("skipped", ""))[:40]))

    # 真跑一班
    before_segments = int(con.execute("SELECT COUNT(*) FROM segments").fetchone()[0])
    r = alarm.run_once(con, cfg, _StubProvider(), now=after)
    after_segments = int(con.execute("SELECT COUNT(*) FROM segments").fetchone()[0])
    results.append(("跑一班会切段打标", r.get("ok") and after_segments > before_segments,
                    f"段 {before_segments}→{after_segments}，处理 {r.get('processed', 0)} 场"))

    results.append(("跑完盖章", alarm._last_day(con) == day_now,
                    f"盖章={alarm._last_day(con)} 今天={day_now}"))

    ok, why = alarm.is_due(con, cfg, now=after + timedelta(hours=3))
    results.append(("同一天不跑第二遍", not ok and "已经跑过" in why, why))

    tomorrow = after + timedelta(days=1)
    ok, why = alarm.is_due(con, cfg, now=tomorrow)
    results.append(("第二天到点会再跑", ok, why))

    # 反向对照：关掉夜间整理，到点也不跑
    import copy as _copy
    cfg2 = load()
    cfg2.data = _copy.deepcopy(cfg2.data)
    cfg2.data["cold"]["nightly"] = False
    ok, why = alarm.is_due(con, cfg2, now=tomorrow)
    results.append(("关掉 nightly 就不跑", not ok and "已关闭" in why, why))

    # 常驻的推荐配置：auto=false（不要白天顺手整理）+ nightly=true（凌晨跑一班）
    # 这两个开关必须独立，否则"关掉白天整理"会把闹钟一起关掉。
    cfg3 = load()
    cfg3.data = _copy.deepcopy(cfg3.data)
    cfg3.data["cold"]["auto"] = False
    cfg3.data["cold"]["nightly"] = True
    ok, why = alarm.is_due(con, cfg3, now=tomorrow)
    results.append(("auto 关掉但 nightly 开着仍然跑", ok, why))

    # serve --once 的空队列行为：新库，没有会话
    tmp2 = cfg.path("paths", "db").parent / "_alarm_smoke2.db"
    for p in (tmp2, Path(str(tmp2) + "-wal"), Path(str(tmp2) + "-shm")):
        p.unlink(missing_ok=True)
    con2 = db.open_db(tmp2, force=True)
    r = alarm.serve(con2, cfg, once=True, now=after, out=lambda *_: None)
    results.append(("空库 --once 不炸", isinstance(r, dict) and bool(r.get("ok")),
                    str(r.get("skipped", f"ran day={r.get('day')}"))[:40]))
    con2.close()

    con.close()
    for p in (tmp, tmp2, Path(str(tmp) + "-wal"), Path(str(tmp) + "-shm"),
              Path(str(tmp2) + "-wal"), Path(str(tmp2) + "-shm")):
        p.unlink(missing_ok=True)

    width = max(len(r[0]) for r in results)
    ok_all = True
    print("闹钟验收：定时整理\n")
    for name, good, detail in results:
        if not good:
            ok_all = False
        print(f"  [{'PASS' if good else 'FAIL'}] {name.ljust(width)}  {detail}")
    print()
    print("全部通过" if ok_all else "存在失败项")
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
