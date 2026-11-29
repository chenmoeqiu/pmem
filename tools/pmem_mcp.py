"""MCP server：把 pmem 变成一个"工具"，让任何 MCP 宿主（DSH、Claude、Cursor…）直接用。

为什么是 MCP 而不是插件：宿主不需要为 pmem 写一行适配代码——宿主本来就支持 MCP。
这也是"不绑定 DSH"的一个自然延伸：换一个宿主，只要它也支持 MCP，接法不变。

传输：stdio，一行一个 JSON-RPC 对象（MCP 标准做法），零第三方依赖。

暴露四个工具：
    pmem_context  取这一轮该给模型的上下文（messages 原样交给模型）
    pmem_note     记一条消息（时间由 pmem 盖章）
    pmem_search   只查原文，不生成（调试/手动查用）
    pmem_daily    立刻整理一班（不等闹钟）

手测：
    echo {"jsonrpc":"2.0","id":1,"method":"initialize","params":{}} | python tools/pmem_mcp.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pmem import __version__ as _VERSION  # noqa: E402
from pmem import daily as _daily  # noqa: E402
from pmem import db, llm, ports, prompt, search  # noqa: E402
from pmem.config import load  # noqa: E402

PROTOCOL = "2024-11-05"
SERVER = {"name": "pmem", "version": _VERSION}

TOOLS = [
    {
        "name": "pmem_context",
        "description": (
            "取关于用户的材料（画像 + 最近这段对话 + 检索到的历史）。"
            "返回的是**材料文本**，不是系统提示词：直接读它，用得上就用。"
            "用户提到过去、或话题涉及他自己的背景（工作/住处/偏好/身体/家人/行程）时，先调这个。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "用户这一句话"},
                "source": {"type": "string", "description": "渠道，例如 wechat"},
                "session": {"type": "string", "description": "外部会话 id"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "pmem_note",
        "description": (
            "把一条消息记进本地记忆库。时间由 pmem 自己盖，不要传时间。"
            "每轮对话结束请写两条：用户那句、助手那句。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "role": {"type": "string", "enum": ["user", "assistant"]},
                "source": {"type": "string"},
                "session": {"type": "string"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "pmem_search",
        "description": "只查原文（不做任何生成）。调试或手动核对某个词时用。",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}},
            "required": ["query"],
        },
    },
    {
        "name": "pmem_daily",
        "description": "立刻整理一班（切段+打标），不等凌晨的闹钟。",
        "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer"}}},
    },
]


def _cfg_db(cfg):
    """库路径：默认取配置；`PMEM_DB` 可覆盖（验收时用临时库，别碰真实数据）。"""
    import os
    override = os.environ.get("PMEM_DB")
    return db.open_db(Path(override) if override else cfg.path("paths", "db"))


MATERIAL_BLOCKS = (prompt.BLOCK_PROFILE, prompt.BLOCK_HOT,
                   prompt.BLOCK_HITS, prompt.BLOCK_NOW)


def _materials_only(ctx: dict) -> str:
    """只把**材料块**交出去，绝不带 pmem 自己的口径与人设。

    宿主（DSH/微信）已经有自己的系统提示词；如果这里把 pmem 的 BASE 和 persona.md
    也塞过去，模型会同时收到两个人设——实测就出现过"阿懒"和"微信助理"打架。
    """
    blocks = [m["content"] for m in (ctx.get("messages") or [])
              if m.get("role") == "system"
              and m.get("content", "").startswith(MATERIAL_BLOCKS)]
    if not blocks:
        return "（这次没有取到相关材料；按你自己的判断正常回答。）"
    body = "\n\n".join(blocks)
    meta = []
    if ctx.get("need_recall"):
        meta.append(f"检索了历史，命中 {ctx.get('retrieved', 0)} 条")
    if ctx.get("keywords"):
        meta.append("关键词：" + "、".join(ctx["keywords"][:4]))
    head = ("（材料来自本地记忆库，可能相关也可能无关；用不上就忽略。"
            + ("｜" + "；".join(meta) if meta else "") + "）\n\n")
    return head + body


def _call_tool(name: str, args: dict) -> str:
    cfg = load()
    # 渠道/会话缺省：别让模型自己编一个（实测它编出了 "web"，消息落进 live 会话）
    args.setdefault("source", "im")
    args.setdefault("session", "default")

    if name == "pmem_context":
        con = _cfg_db(cfg)
        try:
            prov = llm.build(cfg, force_offline=bool(args.get("offline")))
            r = ports.build_context(con, cfg, prov, str(args.get("text") or ""),
                                    source=args.get("source"),
                                    session=args.get("session"))
            return _materials_only(r)
        finally:
            con.close()

    if name == "pmem_note":
        con = _cfg_db(cfg)
        try:
            r = ports.note(con, cfg, text=str(args.get("text") or ""),
                           role=str(args.get("role") or "user"),
                           source=args.get("source"),
                           session=args.get("session"))
            return json.dumps(r, ensure_ascii=False)
        finally:
            con.close()

    if name == "pmem_search":
        con = _cfg_db(cfg)
        try:
            hits = search.search_multi(con, cfg, [str(args.get("query") or "")],
                                       limit=int(args.get("limit") or 8))
            text = prompt.render_hits(hits, len(hits), 300)
            return text or "（没有命中）"
        finally:
            con.close()

    if name == "pmem_daily":
        con = _cfg_db(cfg)
        try:
            prov = llm.build(cfg)
            r = _daily.run(con, cfg, prov, limit=args.get("limit"))
            return json.dumps(r, ensure_ascii=False)
        finally:
            con.close()

    raise ValueError(f"没有这个工具：{name}")


def _san(text: str) -> str:
    """库里的个别旧数据可能带非法代理字符；写出去之前替换掉，别让整条回复失败。"""
    if not isinstance(text, str):
        return text
    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        return text.encode("utf-8", "replace").decode("utf-8")


def _reply(obj: dict) -> None:
    line = _san(json.dumps(obj, ensure_ascii=False))
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def _result(rid, payload) -> None:
    _reply({"jsonrpc": "2.0", "id": rid, "result": payload})


def _error(rid, code: int, message: str) -> None:
    _reply({"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}})


def main() -> int:
    # 两边都必须显式 UTF-8：Windows 默认按代码页解码标准流，
    # 中文一进去就成乱码甚至代理字符（实测过：note 直接报 UnicodeEncodeError）。
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue

        method = msg.get("method")
        rid = msg.get("id")
        params = msg.get("params") or {}

        if method == "initialize":
            _result(rid, {
                "protocolVersion": params.get("protocolVersion") or PROTOCOL,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER,
            })
        elif method in ("notifications/initialized", "initialized"):
            continue
        elif method == "tools/list":
            _result(rid, {"tools": TOOLS})
        elif method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            try:
                text = _san(_call_tool(name, args))
                _result(rid, {"content": [{"type": "text", "text": text}],
                              "isError": False})
            except Exception as e:
                _result(rid, {"content": [{"type": "text",
                                           "text": f"{type(e).__name__}: {e}"}],
                              "isError": True})
        elif method == "ping":
            _result(rid, {})
        elif rid is not None:
            _error(rid, -32601, f"不支持的方法：{method}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
