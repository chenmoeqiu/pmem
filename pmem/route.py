"""路由：决定"要不要回忆"。

三种来源，按可靠性排：
1. rule    规则下限保护——出现"上次/之前/记得"这类明确信号，模型说不用查也要查
2. model   模型判定——领域、关键词、歧义
3. offline 无 key 时的纯规则

规则不是用来省调用的，是用来兜住模型漏判的。延迟你已明确可以接受，
所以这里优先准确率而不是省一次请求。
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from . import clock

# 比对关键词是否出自原话时用：忽略大小写、空格、连字符等
_NORM_RE = re.compile(r"[^0-9a-z\u4e00-\u9fff]")


def _canon(s: str) -> str:
    return _NORM_RE.sub("", (s or "").lower())

# 明确的"回溯"信号：命中就强制 need_recall
RECALL_HINTS = (
    "上次", "上一次", "之前", "以前", "我说过", "我跟你说", "记得", "还记得",
    "那次", "那件事", "刚才说", "继续那个", "前面提到", "前几天", "上周",
    "上个月", "去年", "历史", "回顾", "当时",
)
# "工作"信号：只在没有模型可用时作为兜底
WORK_HINTS = (
    "论文", "代码", "报错", "调试", "调研", "评估", "实现", "架构", "方案",
    "写一个", "改一下", "优化", "分析", "计算", "推导", "sql", "python", "api",
)
# 指代不明信号：只在"要回溯但没有关键词"时才判为歧义
VAGUE_HINTS = ("那件事", "那个事", "就那个", "那个东西", "那玩意儿", "这件事", "那个")


@dataclass
class Decision:
    domain: str = "casual"
    need_recall: bool = False
    keywords: list[str] = field(default_factory=list)
    ambiguous: bool = False
    source: str = "rule"
    reason: str = ""
    latency_ms: int = 0
    model: str | None = None
    tokens_in: int | None = None
    tokens_out: int | None = None
    raw: dict[str, Any] = field(default_factory=dict)
    escalated: bool = False
    # 从已批准词表里选出的标签：标签是检索主路径，全文只是兜底
    tags: list[str] = field(default_factory=list)
    # 查询计划：路由看完清单后决定"查这几条"，可以是空的。
    # [{"kind": "tag"|"text"|"time", "value": "..."}]
    queries: list[dict[str, Any]] = field(default_factory=list)
    # 这段要不要进个人记忆。false = 只是在让 AI 干活，不该污染回忆
    record: bool = True
    # 这段输入涉及哪几个"背景维度"（主题/地点/机构/人物/任务/情绪）：
    # 没有关键词的通用问题（"温德姆是什么体系的"）靠它按维度取同类记录
    dims: list[str] = field(default_factory=list)
    # 时间范围（ISO UTC）：问"某一天/某段时间"时用来过滤，不指望日期出现在原文里
    date_from: str | None = None
    date_to: str | None = None

    def to_json(self) -> str:
        return json.dumps(
            {"domain": self.domain, "need_recall": self.need_recall,
             "keywords": self.keywords, "ambiguous": self.ambiguous,
             "tags": self.tags, "dims": self.dims,
             "date_from": self.date_from, "date_to": self.date_to},
            ensure_ascii=False,
        )


_DIM_NAMES = ("主题", "地点", "机构", "人物", "任务", "情绪")

_RE_ISO = re.compile(r"(\d{4})\s*[-/年]\s*(\d{1,2})\s*[-/月]\s*(\d{1,2})")
_RE_MD = re.compile(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]")


def _day_range(year: int, month: int, day: int, off: float) -> tuple[str, str] | None:
    """本地某一天 → [当天 00:00, 当天 23:59:59] 的 UTC ISO 区间。"""
    try:
        start = datetime(year, month, day, tzinfo=timezone(timedelta(hours=off)))
    except ValueError:
        return None
    end = start + timedelta(days=1) - timedelta(seconds=1)
    return (start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            end.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"))


def parse_time_range(text: str, off: float, now: datetime | None = None
                     ) -> tuple[str | None, str | None]:
    """从用户这句话里抠时间范围。抠不到就 (None, None)——绝不猜。

    支持：2026-03-05 / 2026年3月5日 / 3月5日（按最近一次，不跨未来）/
          今天 / 昨天 / 前天 / 上周。
    """
    now = now or datetime.now(timezone.utc)
    local_now = now.astimezone(timezone(timedelta(hours=off)))
    t = text or ""

    m = _RE_ISO.search(t)
    if m:
        return _day_range(int(m.group(1)), int(m.group(2)), int(m.group(3)), off) or (None, None)

    m = _RE_MD.search(t)
    if m:
        month, day = int(m.group(1)), int(m.group(2))
        year = local_now.year
        rng = _day_range(year, month, day, off)
        if rng and rng[0] > local_now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"):
            rng = _day_range(year - 1, month, day, off) or rng
        return rng or (None, None)

    for word, back in (("前天", 2), ("昨天", 1), ("今天", 0)):
        if word in t:
            d = local_now - timedelta(days=back)
            return _day_range(d.year, d.month, d.day, off) or (None, None)

    if "上周" in t:
        start = local_now - timedelta(days=local_now.weekday() + 7)
        rng = _day_range(start.year, start.month, start.day, off)
        if not rng:
            return None, None
        end = (start + timedelta(days=6))
        end_rng = _day_range(end.year, end.month, end.day, off)
        return rng[0], (end_rng[1] if end_rng else None)

    return None, None


def _norm_dims(v: Any) -> list[str]:
    """只认六个维度名；模型给别的就丢掉。"""
    out: list[str] = []
    if isinstance(v, str):
        v = [v]
    for x in (v or []):
        name = str(x).strip()
        if name in _DIM_NAMES and name not in out:
            out.append(name)
    return out[:3]


def _norm_tags(v: Any, vocab: list[str] | None) -> list[str]:
    """只保留**在已批准词表里**的标签，最多 3 个。模型爱编，编的就丢。"""
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list):
        return []
    allowed = set(vocab or [])
    out: list[str] = []
    for x in v:
        s = str(x).strip()
        if not s or s in out:
            continue
        if allowed and s not in allowed:
            continue
        out.append(s)
        if len(out) >= 3:
            break
    return out


def _literal_tags(text: str, vocab: list[str] | None) -> list[str]:
    """离线/兜底用：用户这句话里直接出现的标签名（忽略大小写空格）。"""
    t = _canon(text)
    if not t:
        return []
    return [v for v in (vocab or []) if _canon(v) and _canon(v) in t][:3]


def _norm_domain(v: Any) -> str:
    s = str(v or "").strip().lower()
    if s in ("work", "工作", "专业", "task"):
        return "work"
    return "casual"


def _norm_keywords(v: Any) -> list[str]:
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list):
        return []
    out, seen = [], set()
    for x in v:
        s = str(x).strip()
        if not s or len(s) > 40 or s in seen:
            continue
        seen.add(s)
        out.append(s)
        if len(out) >= 4:
            break
    return out


_KINDS = {"tag", "text", "time"}


def _norm_queries(raw: Any) -> list[dict[str, str]]:
    """规范化查询计划。接受 [{"kind","value"}] 或裸字符串（当 text 处理）。"""
    out: list[dict[str, str]] = []
    if isinstance(raw, str):
        raw = [raw]
    for item in (raw or []):
        if isinstance(item, str):
            kind, value = "text", item
        elif isinstance(item, dict):
            kind = str(item.get("kind") or "text").strip().lower()
            value = str(item.get("value") or item.get("q") or "").strip()
        else:
            continue
        if kind not in _KINDS:
            kind = "text"
        if value and len(value) <= 40:
            out.append({"kind": kind, "value": value})
        if len(out) >= 5:
            break
    return out


def _with_time(d: "Decision", text: str, utc_offset_hours: float = 8.0) -> "Decision":
    """从这句话里抠时间范围，并把它变成计划里的一条 time 查询。"""
    d.date_from, d.date_to = parse_time_range(text, utc_offset_hours)
    if (d.date_from or d.date_to) and not any(q.get("kind") == "time" for q in d.queries):
        d.queries.append({"kind": "time", "value": (d.date_from or "")[:10]})
    return d


def decide(provider, user_text: str, recent: list[dict],
           vocab: list[str] | None = None,
           catalogue: str = "",
           utc_offset_hours: float = 8.0) -> Decision:
    """一次判定：domain（工作隔离）+ record（要不要记）+ queries（要查什么）。

    `catalogue` 是 `catalog.build()` 给的"可查清单"——路由看着它做决定，
    而不是凭想象猜库里有什么。
    """
    t0 = time.time()
    text = user_text or ""
    force_recall = any(w in text for w in RECALL_HINTS)
    low = text.lower()
    fallback_domain = "work" if any(w in low for w in WORK_HINTS) else "casual"

    try:
        data, usage = provider.classify(text, recent, vocab, catalogue=catalogue)
    except Exception as e:
        # 模型不可用：保守处理——记下来，但只按原句里的回溯信号决定要不要查
        d = Decision(
            domain=fallback_domain,
            record=True,
            queries=[{"kind": "text", "value": w} for w in RECALL_HINTS if w in text][:2],
            ambiguous=False,
            source="rule",
            reason=f"模型不可用，退回规则：{type(e).__name__}",
            latency_ms=int((time.time() - t0) * 1000),
            tags=_literal_tags(text, vocab),
            need_recall=force_recall,
            keywords=[w for w in RECALL_HINTS if w in text][:3],
        )
        return _with_time(d, text, utc_offset_hours)

    queries = _norm_queries(data.get("queries"))
    domain = _norm_domain(data.get("domain")) if data.get("domain") is not None else fallback_domain
    d = Decision(
        domain=domain,
        record=bool(data.get("record", True)),
        queries=queries,
        ambiguous=bool(data.get("ambiguous")),
        source=getattr(provider, "name", "model"),
        reason=str(data.get("reason") or "")[:160],
        latency_ms=int((time.time() - t0) * 1000),
        model=usage.get("model"),
        tokens_in=usage.get("tokens_in"),
        tokens_out=usage.get("tokens_out"),
        raw=data,
        tags=_norm_tags(data.get("tags"), vocab),
    )

    # 规则下限：用户明确说了"上次/之前"，但路由没给任何查询 → 补一条按原文词查
    if force_recall and not d.queries:
        for w in RECALL_HINTS:
            if w in text:
                d.queries = [{"kind": "text", "value": w}]
                d.reason = (d.reason + "｜规则补正：命中回溯信号").strip("｜")
                break

    # 兼容老字段：keywords / need_recall 由 queries 派生，供日志与旧调用方使用
    d.keywords = [q["value"] for q in d.queries if q["kind"] == "text"][:3]
    d.need_recall = bool(d.queries)
    return _with_time(d, text, utc_offset_hours)


def log_decision(
    con: sqlite3.Connection,
    *,
    conversation_id: int | None,
    user_text: str,
    d: Decision,
    hits: int,
) -> None:
    con.execute(
        """INSERT INTO routing_log
               (conversation_id, input_preview, domain, need_recall, keywords,
                ambiguous, source, reason, hits, latency_ms, model,
                tokens_in, tokens_out, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (conversation_id, user_text.replace("\n", " ")[:120], d.domain,
         int(d.need_recall), json.dumps(d.keywords, ensure_ascii=False),
         int(d.ambiguous), d.source, d.reason, hits, d.latency_ms,
         d.model, d.tokens_in, d.tokens_out, clock.now_utc_iso()),
    )


def recent_logs(con: sqlite3.Connection, limit: int = 20) -> list[dict]:
    off_row = con.execute(
        "SELECT * FROM routing_log ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    out = []
    for r in off_row:
        d = {k: r[k] for k in r.keys()}
        d["created_at_local"] = clock.local_str(d["created_at"])
        try:
            d["keywords"] = json.loads(d["keywords"] or "[]")
        except Exception:
            d["keywords"] = []
        out.append(d)
    return out
