"""对外接口层：给运行时（DSH 或任何 agent 程序）用的两个出口。

设计原则（docs/DESIGN.md 第 12 节"接入"）：
- **上下文的决定权 100% 在 pmem**。运行时不许自己拼上下文、不许有自己的历史来源，
  只能拿 `build_context()` 返回的这一份。
- 时间戳只由 pmem 盖章，`note()` 不接受调用方传入"现在几点"。
- 这两个函数不生成任何东西，也不做任何决策以外的推断——生成是运行时的事。

为什么不做成"可插拔的抽象接口"：因为这两条命令就是最小公约数。
任何程序会调命令行，就已经是合法接入方，不需要预留插槽。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from . import clock, store
from .config import Config


def _live_conversation(con: sqlite3.Connection, off: float) -> int:
    stamp, _ = clock.local_stamp(None, off)
    day = stamp.split("-")[0]
    return store.upsert_conversation(
        con, source="live", source_id=f"live-{day}",
        title=f"实时对话 {day[:4]}-{day[4:6]}-{day[6:]}",
        started_at=clock.now_utc_iso(), time_precision="message",
    )


def _im_conversation(con: sqlite3.Connection, source: str, session: str) -> int:
    """IM 会话：按（来源, 外部会话 id）稳定落到同一场，跨天续聊也不断开。

    为什么不复用 `_live_conversation`：那是一天一场，IM 一天几百轮会把
    话题全挤进一场，切段和热窗都会失真。
    """
    src = (source or "im").strip() or "im"
    sid = f"im:{src}:{(session or 'default').strip()}"
    return store.upsert_conversation(
        con, source=src, source_id=sid,
        title=f"{src} 会话 {(session or 'default')[:12]}",
        started_at=clock.now_utc_iso(), time_precision="message")


def build_context(
    con: sqlite3.Connection,
    cfg: Config,
    provider,
    text: str,
    *,
    source: str | None = None,
    session: str | None = None,
) -> dict[str, Any]:
    """把"该带什么上下文"算出来，交给运行时去生成。**不写库、不生成。**

    `source` / `session` 给 IM 用：同一个外部会话稳定映射到同一场 pmem 会话，
    这样热窗的"最近对话"和 note 的落点是一致的。
    """
    off = float(cfg.get("runtime", "utc_offset_hours", default=8))
    live = (_im_conversation(con, source, session) if session
            else _live_conversation(con, off))

    # 组装只有一份实现：直接委托给对话链路（见了 chat._gather）。
    # 以前这里抄了一遍路由/检索/组装，于是改一边漏一边。
    from . import chat as _chat

    sess = _chat.ChatSession(con, cfg, provider)
    sess.conversation_id = live
    g = sess.preview(text)
    d = g["decision"]

    return {
        "messages": g["messages"],
        "hot_text": g["hot_text"],
        "hits_text": g["hits_text"],
        "domain": d.domain,
        "record": d.record,
        "need_recall": d.need_recall,
        "keywords": d.keywords,
        "tags": d.tags,
        "ambiguous": d.ambiguous,
        "retrieved": len(g["hits"]),
        "used": len(g["hits"]),
        "reason": d.reason,
    }


def note(
    con: sqlite3.Connection,
    cfg: Config,
    *,
    text: str,
    role: str = "user",
    conversation_id: int | None = None,
    source: str | None = None,
    session: str | None = None,
    attachments: list[str] | None = None,
    describe: bool = False,
    provider=None,
) -> dict[str, Any]:
    """写一条消息（可带附件）。**时间由 pmem 盖章**，调用方无权传入。

    `source` / `session`：IM 场景下把不同平台、不同外部会话分开落库，
    否则一天几百轮全挤进「实时对话 <日期>」一场。

    `attachments`：IM 收到的图片/文件路径。**这就补上了"IM 收图入口"**——
    图片按 sha256 落盘、挂到这条消息上，原文与附件都保留。
    `describe=True` 时顺便写一句话描述（每张一次视觉调用），默认关闭：
    描述可以事后用 `pmem describe` 补，不必在收图时阻塞。
    """
    text = (text or "").strip()
    if not text:
        raise ValueError("缺少 text")
    off = float(cfg.get("runtime", "utc_offset_hours", default=8))
    if conversation_id:
        cid = conversation_id
    elif session:
        cid = _im_conversation(con, source or "im", session)
    else:
        cid = _live_conversation(con, off)
    now_iso = clock.now_utc_iso()
    mid = store.add_message(
        con, conversation_id=cid, role=role, origin=role,
        content=text, created_at=now_iso,
        time_precision="message", source=(source or "live"),
    )
    out: dict[str, Any] = {"message_id": mid, "conversation_id": cid,
                           "created_at": now_iso}

    if attachments:
        media = cfg.path("paths", "media")
        saved: list[dict[str, Any]] = []
        errors: list[str] = []
        for raw in attachments:
            p = Path(raw)
            if not p.exists() or not p.is_file():
                errors.append(f"文件不存在：{raw}")
                continue
            try:
                aid, rel, is_new = store.store_attachment(
                    con, media, data=p.read_bytes(), orig_name=p.name,
                    when_iso=None, message_id=mid, conversation_id=cid,
                    utc_offset_hours=off)
            except Exception as e:  # noqa: BLE001
                errors.append(f"{p.name} 存附件失败：{type(e).__name__}")
                continue
            saved.append({"attachment_id": aid, "path": rel, "new": bool(is_new)})
        out["attachments"] = saved
        out["attachment_errors"] = errors
        if describe and saved and provider is not None:
            from . import images as _images
            out["described"] = _images.describe_batch(
                con, cfg, provider,
                ids=[int(s["attachment_id"]) for s in saved])

    # 一轮结束（助手那条写完）顺手整理转冷的会话——"闲时"的默认触发点：
    # 调用方只管写，整理自己发生。队列空时只是一次 SQL，不影响这一轮。
    if role == "assistant":
        try:
            from . import daily as _daily
            out["daily"] = _daily.maybe_auto(con, cfg, provider)
        except Exception as e:  # noqa: BLE001
            out["daily"] = {"ok": False, "error": type(e).__name__}
    return out
