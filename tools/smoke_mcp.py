"""验收：MCP server（stdio JSON-RPC）。

这是"宿主接进来"的那条路：DSH 通过 @deepseek-ai/dsh-mcp-client 连上它，
pmem 就变成宿主可调用的四个工具。

1. initialize 回服务器名与协议版本
2. tools/list 给出四个工具，名字与 schema 齐全
3. tools/call pmem_context 返回可直发的 messages
4. tools/call pmem_note 写进库（库由 PMEM_DB 指到临时文件）
5. 未知工具/未知方法如实报错，不静默

用法：python tools/smoke_mcp.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from pmem import db  # noqa: E402
from pmem.config import load  # noqa: E402


def main() -> int:
    cfg = load()
    tmp = cfg.path("paths", "db").parent / "_mcp_smoke.db"
    for p in (tmp, Path(str(tmp) + "-wal"), Path(str(tmp) + "-shm")):
        p.unlink(missing_ok=True)
    db.open_db(tmp, force=True).close()

    env = dict(os.environ, PMEM_DB=str(tmp))
    proc = subprocess.Popen(
        [sys.executable, "-u", str(ROOT / "tools" / "pmem_mcp.py")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", cwd=str(ROOT), env=env, bufsize=1,
    )

    def rpc(obj):
        proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        proc.stdin.flush()
        return json.loads(proc.stdout.readline())

    results: list[tuple[str, bool, str]] = []
    try:
        init = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        info = init.get("result", {}).get("serverInfo", {})
        results.append(("initialize 回服务器名",
                        info.get("name") == "pmem" and bool(init["result"]["protocolVersion"]),
                        f"{info} {init['result']['protocolVersion']}"))

        tools = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
        names = [t["name"] for t in tools]
        want = ["pmem_context", "pmem_note", "pmem_search", "pmem_daily"]
        results.append(("tools/list 给出四个工具",
                        names == want and all("inputSchema" in t for t in tools),
                        ", ".join(names)))

        ctx = rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                   "params": {"name": "pmem_context",
                              "arguments": {"text": "我上次说那台相机", "source": "mcp",
                                            "session": "smoke"}}})
        text = ctx["result"]["content"][0]["text"]
        # 关键：只给材料，不能把 pmem 自己的口径/人设塞给宿主（那会导致两个人设打架）
        clean = not ctx["result"]["isError"] and "【你是谁" not in text
        results.append(("pmem_context 只返回材料（不带人设）", clean,
                        (text.splitlines()[0] if text else "")[:48]))

        note = rpc({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                    "params": {"name": "pmem_note",
                               "arguments": {"text": "MCP 验收标记", "source": "mcp",
                                             "session": "smoke"}}})
        wrote = json.loads(note["result"]["content"][0]["text"]).get("message_id")
        con = db.open_db(tmp, force=False)
        rows = con.execute("SELECT COUNT(*) FROM messages WHERE content = ?",
                           ("MCP 验收标记",)).fetchone()[0]
        con.close()
        results.append(("pmem_note 写进库", bool(wrote) and rows == 1, f"id={wrote} rows={rows}"))

        bad = rpc({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                   "params": {"name": "nope", "arguments": {}}})
        results.append(("未知工具如实报错", bad["result"]["isError"] is True,
                        bad["result"]["content"][0]["text"][:40]))
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=15)
        except Exception:
            proc.kill()
        for p in (tmp, Path(str(tmp) + "-wal"), Path(str(tmp) + "-shm")):
            p.unlink(missing_ok=True)

    width = max(len(r[0]) for r in results)
    ok_all = True
    print("MCP 验收：宿主接入通道\n")
    for name, ok, detail in results:
        if not ok:
            ok_all = False
        print(f"  [{'PASS' if ok else 'FAIL'}] {name.ljust(width)}  {detail}")
    print()
    print("全部通过" if ok_all else "存在失败项")
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
