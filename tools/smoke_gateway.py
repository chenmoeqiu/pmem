"""验收：门口（常驻 HTTP 接口）。

验证的是"外部能不能把消息递进 pmem"，不是 pmem 内部逻辑（那是别的套件）。

1. `GET /health` 通，且报的 pending 与库一致
2. 只监听 127.0.0.1（不是 0.0.0.0）
3. `POST /note` 写进库：消息数 +1，返回 message_id
4. 同一 (source, session) 两次 note 落进同一场会话
5. `POST /note` 缺 text → 400 且不写库
6. `POST /context` 返回 messages / need_recall
7. `POST /daily` 离线时如实报错（ok=false）
8. 未知端点 → 404
9. body 不是 JSON 对象 → 400
10. `role=assistant` 也能写（不是只收用户消息）

用法：python tools/smoke_gateway.py
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from pmem import db, gateway  # noqa: E402
from pmem.config import load  # noqa: E402


def main() -> int:
    cfg = load()
    tmp = cfg.path("paths", "db").parent / "_gateway_smoke.db"
    for p in (tmp, Path(str(tmp) + "-wal"), Path(str(tmp) + "-shm")):
        p.unlink(missing_ok=True)
    con = db.open_db(tmp, force=True)

    srv, _th, url = gateway.serve_in_thread(tmp, cfg, port=0)
    results: list[tuple[str, bool, str]] = []

    def get(path: str) -> tuple[int, dict]:
        try:
            with urllib.request.urlopen(url + path, timeout=10) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode() or "{}")

    def post(path: str, body) -> tuple[int, dict]:
        data = body if isinstance(body, (bytes, str)) else json.dumps(body).encode()
        req = urllib.request.Request(url + path, data=data if isinstance(data, bytes) else data.encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            raw = e.read().decode()
            return e.code, (json.loads(raw) if raw else {})

    def count() -> int:
        return int(con.execute("SELECT COUNT(*) FROM messages").fetchone()[0])

    try:
        code, body = get("/health")
        results.append(("GET /health 通", code == 200 and body.get("ok") is True,
                        f"{code} {body}"))

        host = srv.server_address[0]
        results.append(("只监听本机", host == "127.0.0.1", host))

        before = count()
        code, body = post("/note", {"text": "门口通了", "source": "gw", "session": "a"})
        results.append(("POST /note 写进库", code == 200 and count() == before + 1,
                        f"{code} id={body.get('note', {}).get('message_id')}"))

        code2, body2 = post("/note", {"text": "第二句", "source": "gw", "session": "a"})
        same = (body2.get("note", {}).get("conversation_id")
                == body.get("note", {}).get("conversation_id"))
        results.append(("同一 session 落同一会话", code2 == 200 and same,
                        f"{body.get('note', {}).get('conversation_id')} vs "
                        f"{body2.get('note', {}).get('conversation_id')}"))

        before = count()
        code, body = post("/note", {"source": "gw", "session": "a"})
        results.append(("缺 text 报 400 且不写库",
                        code == 400 and count() == before, f"{code} {body.get('error', '')[:30]}"))

        code, body = post("/context", {"text": "门口通了", "offline": True,
                                       "source": "gw", "session": "a"})
        ctx = body.get("context") or {}
        results.append(("POST /context 返回上下文",
                        code == 200 and "messages" in ctx and "need_recall" in ctx,
                        f"{code} need_recall={ctx.get('need_recall')} "
                        f"msgs={len(ctx.get('messages') or [])}"))

        code, body = post("/daily", {"offline": True})
        results.append(("POST /daily 离线如实报错", code == 400 and body.get("ok") is False,
                        f"{code} {str(body.get('daily', {}).get('reason'))[:30]}"))

        code, body = get("/nope")
        results.append(("未知端点 404", code == 404, str(code)))

        code, body = post("/note", '["不是对象"]')
        results.append(("body 不是对象 → 400", code == 400,
                        f"{code} {str(body.get('error'))[:30]}"))

        before = count()
        code, body = post("/note", {"text": "助手那句", "role": "assistant",
                                    "source": "gw", "session": "a"})
        results.append(("role=assistant 也能写", code == 200 and count() == before + 1,
                        f"{code}"))

        code, body = get("/health")
        pending = int(con.execute(
            "SELECT COUNT(*) FROM cold_queue WHERE done_at IS NULL").fetchone()[0])
        results.append(("/health 的 pending 与库一致", body.get("pending") == pending,
                        f"接口 {body.get('pending')} / 库 {pending}"))
    finally:
        srv.shutdown()
        con.close()
        for p in (tmp, Path(str(tmp) + "-wal"), Path(str(tmp) + "-shm")):
            p.unlink(missing_ok=True)

    width = max(len(r[0]) for r in results)
    ok_all = True
    print("门口验收：常驻 HTTP 接口\n")
    for name, good, detail in results:
        if not good:
            ok_all = False
        print(f"  [{'PASS' if good else 'FAIL'}] {name.ljust(width)}  {detail}")
    print()
    print("全部通过" if ok_all else "存在失败项")
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
