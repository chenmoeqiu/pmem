"""参考客户端：把「宿主怎么接 pmem」写成可抄的几十行。

任何适配器（DSH 插件、微信桥、你自己的脚本）要做的就三件事：
取上下文 → 交给模型 → 把两条消息记下来。这个文件是那三件事的最小实现。

命令行用法：

    python tools/pmem_client.py health
    python tools/pmem_client.py note "今天去了丙市" --source wechat --session wx-1
    python tools/pmem_client.py context "上次说的那台设备" --offline
    python tools/pmem_client.py daily

作为库用法（适配器里 import 它，或照抄）：

    from pmem_client import note, context
    ctx = context("上次说的那台设备")          # 给模型看的 messages
    ...调模型...
    note("上次说的那台设备", role="user")
    note(答案, role="assistant")

地址从环境变量 `PMEM_URL` 读，默认 http://127.0.0.1:8765（`pmem serve` 起的门口）。
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any

BASE = os.environ.get("PMEM_URL", "http://127.0.0.1:8765").rstrip("/")


def _call(path: str, body: dict[str, Any] | None = None, *, timeout: float = 30.0) -> dict:
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(BASE + path, data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return json.loads(raw)
        except Exception:
            return {"ok": False, "error": raw or f"HTTP {e.code}"}
    except Exception as e:
        return {"ok": False, "error": f"连不上 {BASE}（pmem serve 起了吗？）：{e}"}


def health() -> dict:
    return _call("/health", None, timeout=5)


def note(text: str, *, role: str = "user", source: str | None = None,
         session: str | None = None, attach: list[str] | None = None) -> dict:
    body: dict[str, Any] = {"text": text, "role": role}
    if source:
        body["source"] = source
    if session:
        body["session"] = session
    if attach:
        body["attach"] = attach
    return _call("/note", body)


def context(text: str, *, source: str | None = None, session: str | None = None,
            offline: bool = False) -> dict:
    body: dict[str, Any] = {"text": text, "offline": offline}
    if source:
        body["source"] = source
    if session:
        body["session"] = session
    r = _call("/context", body, timeout=120.0)
    return r.get("context") or r


def daily(*, offline: bool = False, limit: int | None = None) -> dict:
    body: dict[str, Any] = {"offline": offline}
    if limit is not None:
        body["limit"] = limit
    return _call("/daily", body, timeout=600.0)


def respond(text: str, call_model, *, source: str | None = None,
            session: str | None = None, offline: bool = False) -> str:
    """参考实现：宿主该做的三件事，全在这里。

    `call_model(messages) -> str` 是你的模型调用（随便什么 SDK）。

    只把 `ctx["messages"]` 原样交给模型，**不要**再把宿主自己的历史拼上去——
    上下文只有 pmem 这一个来源（见 docs/REQUIREMENTS.md 第 4 节第 5 条）。
    把宿主历史也塞进去，等于每轮付两份 token，模型还会同时看到两套记忆。
    """
    ctx = context(text, source=source, session=session, offline=offline)
    messages = ctx.get("messages") or []
    if not messages:
        return f"（取上下文失败：{ctx.get('error', '没有 messages')}）"
    reply = call_model(messages)
    note(text, role="user", source=source, session=session)
    note(reply, role="assistant", source=source, session=session)
    return reply


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    cmd, rest = argv[0], argv[1:]
    args: dict[str, Any] = {}
    positional: list[str] = []
    i = 0
    while i < len(rest):
        a = rest[i]
        if a == "--source" and i + 1 < len(rest):
            args["source"] = rest[i + 1]; i += 2
        elif a == "--session" and i + 1 < len(rest):
            args["session"] = rest[i + 1]; i += 2
        elif a == "--role" and i + 1 < len(rest):
            args["role"] = rest[i + 1]; i += 2
        elif a == "--offline":
            args["offline"] = True; i += 1
        else:
            positional.append(a); i += 1

    if cmd == "health":
        r = health()
    elif cmd == "note":
        r = note(" ".join(positional), **args)
    elif cmd == "context":
        r = context(" ".join(positional), **args)
    elif cmd == "daily":
        r = daily(**args)
    else:
        print(f"不认识：{cmd}")
        return 2

    print(json.dumps(r, ensure_ascii=False, indent=2))
    return 0 if r.get("ok", True) else 1


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    sys.exit(main(sys.argv[1:]))
