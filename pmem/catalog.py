"""可查清单：告诉路由"库里到底有什么"。

为什么需要它：路由如果不看库存，只能凭想象选类目——会选到没有段挂着的空标签，
也会想不到"手冲咖啡"这类目存在。清单就是给它看的目录。

清单只列**有内容的**（段数 >= 1），否则选了一刀下去是空。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from .config import Config


def build(con: sqlite3.Connection, cfg: Config, *,
          tag_limit: int = 40, recent_segments: int = 10) -> str:
    """一段紧凑的清单文本，直接拼进路由的提示词。"""
    rows = con.execute(
        """SELECT t.dimension, t.name, COUNT(st.segment_id) AS n
             FROM tags t
             JOIN segment_tags st ON st.tag_id = t.id
             JOIN segments s ON s.id = st.segment_id AND s.state = 'active'
            WHERE t.state = 'approved'
            GROUP BY t.id
            ORDER BY n DESC, t.id DESC
            LIMIT ?""", (tag_limit,)).fetchall()
    by_dim: dict[str, list[str]] = {}
    for r in rows:
        by_dim.setdefault(r["dimension"], []).append(f"{r['name']}({r['n']})")

    lines: list[str] = []
    for dim, items in by_dim.items():
        lines.append(f"{dim}：" + "、".join(items))

    segs = con.execute(
        """SELECT title, conversation_id, created_at FROM segments
            WHERE state = 'active'
            ORDER BY id DESC LIMIT ?""", (recent_segments,)).fetchall()
    if segs:
        titles = "、".join((s["title"] or "（无标题）")[:24] for s in segs)
        lines.append("最近整理过的话题：" + titles)

    stats = con.execute(
        """SELECT COUNT(*) AS n FROM messages WHERE state = 'active'""").fetchone()
    lines.append(f"库里有 {stats['n']} 条原话。")
    return "\n".join(lines)
