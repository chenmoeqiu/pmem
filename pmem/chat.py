"""对话链路：路由 -> 检索/热窗 -> 组装 -> 生成 -> 落库。

只有一条主路：材料（画像 + 热段 + 检索命中）都摆到模型面前，由它决定怎么用。
不在代码里判"证据够不够"、也不在代码里替模型反问——那两件事曾经把
"帮我看看这个 JD"这类请求拦住（见 docs/REQUIREMENTS.md 第 2 节）。
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any

from . import clock, prompt, route, search, store
from .config import Config

KIND_CHAT = "chat"
KIND_NOT_FOUND = "not_found"   # 只在手动 /recall 没命中时用


@dataclass
class TurnResult:
    reply: str
    kind: str
    decision: route.Decision
    hits: list[dict[str, Any]] = field(default_factory=list)
    conversation_id: int | None = None
    retrieved: int = 0


def _today_local(off: float) -> str:
    stamp, _ = clock.local_stamp(None, off)
    return stamp.split("-")[0]


class ChatSession:
    def __init__(self, con: sqlite3.Connection, cfg: Config, provider):
        self.con = con
        self.cfg = cfg
        self.provider = provider
        self.off = float(cfg.get("runtime", "utc_offset_hours", default=8))
        self.conversation_id: int | None = None
        # 上一轮"顺手整理"的结果（没触发时是 skipped），给调用方看用
        self.last_daily: dict[str, Any] | None = None

    # ------------------------------------------------------------ 基础

    def ensure_conversation(self) -> int:
        if self.conversation_id is not None:
            return self.conversation_id
        cid = store.upsert_conversation(
            self.con,
            source="live",
            source_id=f"live-{_today_local(self.off)}",
            title=f"实时对话 {_today_local(self.off)[:4]}-{_today_local(self.off)[4:6]}-{_today_local(self.off)[6:]}",
            started_at=clock.now_utc_iso(),
            time_precision="message",
        )
        self.conversation_id = cid
        return cid

    def _recent(self, limit: int = 6) -> list[dict[str, Any]]:
        cid = self.ensure_conversation()
        rows = self.con.execute(
            "SELECT role, content FROM messages "
            "WHERE conversation_id = ? AND state = 'active' ORDER BY seq DESC LIMIT ?",
            (cid, limit),
        ).fetchall()
        return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]

    def _add(self, role: str, content: str) -> int:
        cid = self.ensure_conversation()
        mid = store.add_message(
            self.con, conversation_id=cid, role=role, origin=role,
            content=content, created_at=clock.now_utc_iso(),
            time_precision="message", source="live",
        )
        # 一轮结束（助手那条写完）顺手整理"睡过去的那一段"。
        # 队列空时只是一次 SQL；失败不能影响对话，所以整块兜住。
        if role == "assistant":
            try:
                from . import daily as _daily
                self.last_daily = _daily.maybe_auto(self.con, self.cfg, self.provider)
            except Exception as e:  # noqa: BLE001
                self.last_daily = {"ok": False, "error": type(e).__name__}
        return mid

    # ------------------------------------------------------------ 主流程

    def _vocab_names(self) -> list[str]:
        """已批准标签名，给路由选标签用。一次会话内不变，缓存起来。"""
        vocab = getattr(self, "_vocab", None)
        if vocab is None:
            from . import tagging
            vocab = [t["name"] for t in tagging.vocabulary(self.con)]
            self._vocab = vocab
        return vocab

    def _gather(self, user_text: str, *, force_recall: bool = False,
                touch_boundary: bool = True) -> dict[str, Any]:
        """路由 + 检索 + 组装。**不写消息**，两个入口（respond / preview）共用这一份。"""
        # 1. 热记忆边界 = 当前"清醒段"的起点。注入与检索排除必须**同源**，
        #    否则会出现"既没注入又查不到"的空洞（滑出去的内容必须可检索）。
        since = search.segment_start_iso(self.con, self.cfg)
        if since:
            if touch_boundary:
                # 睡了一觉：上一段转冷，只入队；真正的切段+打标留到闲时（谷价时段）
                from . import tagging
                tagging.mark_cold_before(self.con, since)
        else:
            since = clock.window_start_iso(
                int(self.cfg.get("chat", "hot_hours", default=24)))

        # 2. 路由 = 规划器：给它"可查清单"，由它决定 domain（工作隔离）、record 与要查什么
        from . import catalog
        cat = catalog.build(self.con, self.cfg)
        d = route.decide(self.provider, user_text, self._recent(),
                         vocab=self._vocab_names(), catalogue=cat,
                         utc_offset_hours=self.off)
        if force_recall and not d.queries:
            d.queries = [{"kind": "text", "value": user_text[:20]}]
            d.reason = (d.reason + "｜手动强制检索").strip("｜")

        # domain=work 时做上下文隔离：不注入闲聊热窗，只保留按需检索
        if d.domain == "work":
            hot: list[dict[str, Any]] = []
        else:
            hot = search.hot_window(
                self.con, self.cfg,
                hours=int(self.cfg.get("chat", "hot_hours", default=24)),
                mention=user_text, since=since,
            )

        # 3. 按计划执行：查不到就没贡献，不做白名单校验（执行即校验）
        limit = int(self.cfg.get("chat", "hits_limit", default=8))
        hits: list[dict[str, Any]] = []
        for q in (d.queries or []):
            kind = q.get("kind")
            value = (q.get("value") or "").strip()
            if not value:
                continue
            if kind == "tag":
                hits = search.merge_hits(
                    hits,
                    search.search_by_tag(self.con, self.cfg, value,
                                         limit=max(3, limit // 2),
                                         mention=user_text, exclude_since=since),
                    limit)
            elif kind == "text":
                hits = search.merge_hits(
                    hits,
                    search.search_multi(self.con, self.cfg, [value],
                                        limit=max(3, limit // 2),
                                        mention=user_text, exclude_since=since,
                                        since=d.date_from, until=d.date_to),
                    limit)

        # 计划里只给了时间（"三月五号那天我干了什么"）：按时间窗取
        if not hits and (d.date_from or d.date_to):
            hits = search.search_multi(
                self.con, self.cfg, [user_text[:12]], limit=limit,
                mention=user_text, exclude_since=since,
                since=d.date_from, until=d.date_to)

        d.keywords = [q.get("value", "") for q in (d.queries or [])
                      if q.get("kind") == "text"][:3]
        d.need_recall = bool(hits)

        # 4. 组装材料（唯一入口）
        hot_text = prompt.render_hot(
            hot, int(self.cfg.get("chat", "hot_max_tokens", default=0))
        )
        hits_text = prompt.render_hits(
            hits,
            int(self.cfg.get("chat", "hits_limit", default=8)),
            int(self.cfg.get("chat", "hit_max_tokens", default=300)),
        )
        # 图片描述作为"相关图片"附在检索结果后面：不占编号，但模型看得到
        img_terms = [q.get("value", "").strip() for q in (d.queries or [])
                     if q.get("kind") in ("text", "tag") and q.get("value")]
        if d.need_recall and img_terms:
            from . import images as _images
            img_rows: list[dict[str, Any]] = []
            seen_img: set[int] = set()
            for kw in img_terms[:3]:
                for r in _images.search(self.con, kw, limit=2):
                    if r["id"] not in seen_img:
                        seen_img.add(r["id"])
                        img_rows.append(r)
            img_text = _images.render(img_rows)
            if img_text:
                hits_text = f"{hits_text}\n\n【相关图片】\n{img_text}".strip()

        messages = prompt.build_turn_messages(
            user_text,
            persona=prompt.load_persona(self.cfg),
            profile=prompt.load_profile(self.cfg),
            hot=hot_text, hits=hits_text,
            now_line=prompt.current_time_line(self.off),
        )
        return {"decision": d, "hits": hits, "hot_text": hot_text,
                "hits_text": hits_text, "messages": messages, "since": since}

    def preview(self, user_text: str, *, force_recall: bool = False) -> dict[str, Any]:
        """只算上下文、不写库。给运行时（context 出口）用。"""
        text = (user_text or "").strip()
        if not text:
            raise ValueError("空输入")
        return self._gather(text, force_recall=force_recall, touch_boundary=False)

    def respond(self, user_text: str, *, force_recall: bool = False) -> TurnResult:
        user_text = (user_text or "").strip()
        if not user_text:
            raise ValueError("空输入")

        g = self._gather(user_text, force_recall=force_recall)
        d = g["decision"]
        hits = [h for h in g["hits"]]
        messages = g["messages"]

        self._add("user", user_text)
        try:
            t_synth = time.time()
            reply, usage = self.provider.synthesize(messages)
            # 路由和生成是两次独立调用，成本必须合并统计
            d.tokens_in = (d.tokens_in or 0) + (usage.get("tokens_in") or 0)
            d.tokens_out = (d.tokens_out or 0) + (usage.get("tokens_out") or 0)
            d.latency_ms += int((time.time() - t_synth) * 1000)
        except Exception as e:
            reply = f"（生成失败：{type(e).__name__}）我这边模型暂时不可用，但检索本身是正常的。"
            usage = {}

        self._add("assistant", reply)
        route.log_decision(
            self.con, conversation_id=self.conversation_id,
            user_text=user_text, d=d, hits=len(hits),
        )
        return TurnResult(reply, KIND_CHAT, d, hits, self.conversation_id,
                          retrieved=len(hits))

    # ------------------------------------------------------------ 手动

    def recall(self, query: str) -> TurnResult:
        """手动强制检索：绕过路由，直接给原文。"""
        limit = int(self.cfg.get("chat", "hits_limit", default=8))
        since = search.segment_start_iso(self.con, self.cfg) or clock.window_start_iso(
            int(self.cfg.get("chat", "hot_hours", default=24)))
        hits = search.search_multi(
            self.con, self.cfg, [query], limit=limit,
            exclude_conversation=self.conversation_id,
            exclude_since=since,
            mention=query,
        )

        d = route.Decision(domain="casual", need_recall=True, keywords=[query],
                           source="manual", reason="用户手动 /recall")
        if not hits:
            reply = prompt.not_found_reply(query, [query])
            return TurnResult(reply, KIND_NOT_FOUND, d, [], self.conversation_id)
        return TurnResult(prompt.render_hits(hits, len(hits), 400), KIND_CHAT, d,
                          hits, self.conversation_id)
