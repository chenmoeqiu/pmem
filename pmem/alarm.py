"""闹钟：让「转冷整理」自己发生，而不是等人想起来。

原来的整理挂在「一轮对话结束」后面（`daily.maybe_auto`）——只要有人说话，
它会被顺带触发；没人说话，它就永远不跑。而这里的语义是**仿生**的：
人是在睡着的时候整理记忆的，所以整理应该发生在凌晨（也正好是 API 谷价），
跟「你今天说了几句话」无关。

这个模块只做三件事：

1. 判断「今天这一班」跑过没有（按**本地日期**记一天，不按间隔）
2. 到点就跑一次 `daily.run`（它自己会先按边界入队，再消费队列）
3. 提供 `serve()` 常驻循环，以及 `tick()` / `run_once()` 给测试和外部调度器用

不引线程、不引定时库：就是一个 `while` + `sleep`。因为它要能在 NAS、
云服务器、笔记本上以同一种方式跑，而这三处的共同点只有「python 能常驻」。

两种触发方式的区别（都保留）：

| 入口 | 谁会走到 | 适合 |
|---|---|---|
| `maybe_auto`（对话结束顺手） | 有人在聊天时 | 不常驻的轻量用法 |
| `serve`（凌晨定时） | 一直开着时 | 推荐的常驻形态 |
"""

from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

# 今天这一班跑完了没有：本地日期字符串 YYYY-MM-DD
DAY_KEY = "cold_last_day"


def _cfg(cfg, key: str, default):
    try:
        return cfg.get("cold", key, default=default)
    except Exception:
        return default


def target(cfg) -> tuple[int, int]:
    """整理时间点，本地时间。配置写坏时退回 03:30，不要让闹钟把进程搞崩。"""
    raw = str(_cfg(cfg, "at", "03:30") or "03:30")
    try:
        hh, mm = raw.split(":", 1)
        h, m = int(hh), int(mm)
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h, m
    except Exception:
        pass
    return 3, 30


def now_local(cfg, now: datetime | None = None) -> datetime:
    """当前本地时间。`now` 传 UTC（测试用），也可以直接传本地 aware 时间。"""
    if now is None:
        now = datetime.now(timezone.utc)
    off = float(cfg.get("runtime", "utc_offset_hours", default=8) or 8)
    tz = timezone(timedelta(hours=off))
    return now.astimezone(tz)


def _last_day(con: sqlite3.Connection) -> str | None:
    row = con.execute("SELECT value FROM meta WHERE key = ?", (DAY_KEY,)).fetchone()
    return str(row[0]) if row else None


def _mark_day(con: sqlite3.Connection, day: str) -> None:
    con.execute(
        "INSERT INTO meta(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (DAY_KEY, day))
    con.commit()


def is_due(con: sqlite3.Connection, cfg, now: datetime | None = None) -> tuple[bool, str]:
    """现在该不该跑今天这一班。返回 (是否该跑, 一句话原因)。"""
    if not bool(_cfg(cfg, "nightly", True)):
        return False, "夜间整理已关闭（[cold] nightly = false）"
    h, m = target(cfg)
    local = now_local(cfg, now)
    if (local.hour, local.minute) < (h, m):
        return False, f"还没到点（{h:02d}:{m:02d}）"
    day = local.strftime("%Y-%m-%d")
    last = _last_day(con)
    if last == day:
        return False, "今天这一班已经跑过"
    return True, f"到点了（{h:02d}:{m:02d}）"


def _has_cold_candidates(con: sqlite3.Connection, cfg) -> bool:
    """不写队列：检查是否存在可入队整理的冷会话。"""
    from . import search
    since = search.segment_start_iso(con, cfg)
    if not since:
        return False
    row = con.execute(
        """SELECT 1 FROM conversations c
            WHERE c.state = 'active'
              AND COALESCE(c.no_recall, 0) = 0
              AND c.source <> 'task'
              AND EXISTS (SELECT 1 FROM messages m WHERE m.conversation_id = c.id)
              AND NOT EXISTS (SELECT 1 FROM messages m2 WHERE m2.conversation_id = c.id
                               AND (m2.created_at IS NULL OR m2.created_at >= ?))
              AND NOT EXISTS (SELECT 1 FROM segments s WHERE s.conversation_id = c.id)
              AND NOT EXISTS (SELECT 1 FROM cold_queue q WHERE q.conversation_id = c.id)
            LIMIT 1""",
        (since,),
    ).fetchone()
    return row is not None


def run_once(con: sqlite3.Connection, cfg, provider, *,
             now: datetime | None = None) -> dict[str, Any]:
    """真的跑一班。失败/没有模型时**不盖章**，下一轮还会重试。"""
    from . import daily  # 避免循环导入

    h, m = target(cfg)
    day = now_local(cfg, now).strftime("%Y-%m-%d")

    if not daily._usable(provider):
        # 队列空且没有可入队的未整理会话时，空库离线也不算失败（不盖章，保持待机）
        if daily.pending_count(con) == 0 and not _has_cold_candidates(con, cfg):
            return {"ok": True, "skipped": "队列是空的（离线）", "day": day}
        return {"ok": False, "skipped": "没有可用的模型（离线/无 key），队列留着",
                "day": day}

    limit = int(_cfg(cfg, "nightly_limit", 12) or 12)
    stat = daily.run(con, cfg, provider, limit=limit)
    if not stat.get("ok"):
        return {"ok": False, "skipped": stat.get("reason", "整理没有成功"), "day": day}

    _mark_day(con, day)
    return {"ok": True, "day": day, "at": f"{h:02d}:{m:02d}", **stat}


def tick(con: sqlite3.Connection, cfg, provider=None, *,
         now: datetime | None = None) -> dict[str, Any]:
    """一个心跳：到点就跑，不到点就返回原因。供 serve 和测试共用。"""
    ok, why = is_due(con, cfg, now=now)
    if not ok:
        return {"ok": True, "skipped": why}
    if provider is None:
        from . import llm
        provider = llm.build(cfg)
    return run_once(con, cfg, provider, now=now)


def serve(con: sqlite3.Connection, cfg, *,
          interval: float | None = None,
          ticks: int = 0,
          once: bool = False,
          now: datetime | None = None,
          out: Callable[[str], None] = print) -> dict[str, Any]:
    """常驻循环。`ticks` > 0 时跑够次数就停（测试用）；Ctrl+C 干净退出。"""
    step = float(interval if interval is not None else _cfg(cfg, "tick_seconds", 60) or 60)
    step = max(1.0, step)
    h, m = target(cfg)
    out(f"[pmem serve] 常驻中：每天 {h:02d}:{m:02d} 整理一次；心跳 {step:g} 秒。Ctrl+C 退出。")

    done = 0
    try:
        while True:
            r = tick(con, cfg, now=now)
            if r.get("skipped"):
                if not once:
                    pass          # 没到点/已跑过：安静地等下一次心跳
            else:
                out(f"[pmem serve] 整理完成：{r.get('processed', 0)} 场"
                    f"（段 {r.get('segments', 0)} / 标签 {r.get('tags', 0)}，"
                    f"失败 {r.get('failed', 0)}，剩余队列 {r.get('pending', 0)}）")
            done += 1
            if once or (ticks and done >= ticks):
                return r
            time.sleep(step)
    except KeyboardInterrupt:
        out("[pmem serve] 已退出。")
        return {"ok": True, "skipped": "收到 Ctrl+C"}
