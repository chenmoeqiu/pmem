"""门口：让外部程序把消息递进来、把上下文拿回去。

在此之前，pmem 只有 CLI——宿主必须"自己启动一个进程、等它跑完、解析 stdout"。
这个模块把它变成一个**常驻的本地接口**：任何能发 HTTP 的程序（DSH 插件、
微信适配器、你自己的脚本、curl）都能用，语言不限。

三个端点，故意做得很少：

| 端点 | 干什么 | 对应 CLI |
|---|---|---|
| `POST /note` | 记一条消息（用户或助手），时间由 pmem 盖 | `note` |
| `POST /context` | 拿这一轮该给模型的上下文（JSON） | `context` |
| `POST /daily` | 立刻整理一班（不等闹钟） | `daily --now` |
| `GET /health` | 活着吗、队列里几场、今天跑过没有 | `stats` 的一部分 |

几条刻意的取舍：

- **只监听 127.0.0.1**：这是本机进程间的接口，不对外。要跨机器用请自己套隧道。
- **没有鉴权**：本机回环 + 单用户。加 token 只会让"写个脚本试试"变麻烦。
- **每个请求开一个连接**：SQLite 连接不能跨线程共享，而开本地库是几毫秒的事。
  真正的写冲突由 SQLite 自己的锁兜底，且整理是单进程（闹钟）在做。
- **不抛 500 装死**：任何异常都变成 `{"ok": false, "error": "..."}` + 400，方便宿主显示。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import __version__

MAX_BODY = 4 * 1024 * 1024          # 4MB：足够一整段聊天 + 几个附件名，挡住误发的大包


def _json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


class _Handler(BaseHTTPRequestHandler):
    server_version = f"pmem/{__version__}"
    # 由 make_server 塞进来
    db_path: Path
    cfg: Any

    # ---------- 小工具 ----------

    def _send(self, code: int, obj: Any) -> None:
        body = _json_bytes(obj)
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict[str, Any]:
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        if n > MAX_BODY:
            raise ValueError(f"请求太大（{n} 字节）")
        raw = self.rfile.read(n)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("body 必须是 JSON 对象")
        return data

    def _con(self) -> sqlite3.Connection:
        from . import db
        return db.open_db(self.db_path, force=False)

    def log_message(self, fmt: str, *args) -> None:   # 安静：不要每个请求刷一行
        return

    # ---------- 路由 ----------

    def do_GET(self) -> None:                        # noqa: N802 (stdlib 约定)
        try:
            if self.path.split("?")[0] in ("/health", "/"):
                self._health()
                return
            self._send(404, {"ok": False, "error": f"没有这个端点：{self.path}"})
        except Exception as e:                        # pragma: no cover
            self._send(400, {"ok": False, "error": str(e)})

    def do_POST(self) -> None:                       # noqa: N802
        path = self.path.split("?")[0].rstrip("/") or "/"
        try:
            if path == "/note":
                self._note()
            elif path == "/context":
                self._context()
            elif path == "/daily":
                self._daily()
            else:
                self._send(404, {"ok": False, "error": f"没有这个端点：{path}"})
        except ValueError as e:
            self._send(400, {"ok": False, "error": str(e)})
        except Exception as e:
            self._send(400, {"ok": False, "error": f"{type(e).__name__}: {e}"})

    # ---------- 各端点 ----------

    def _health(self) -> None:
        from . import alarm, daily
        con = self._con()
        try:
            day = con.execute("SELECT value FROM meta WHERE key = ?",
                              (alarm.DAY_KEY,)).fetchone()
            self._send(200, {
                "ok": True,
                "version": __version__,
                "pending": daily.pending_count(con),
                "nightly_day": (day[0] if day else None),
                "at": "%02d:%02d" % alarm.target(self.cfg),
            })
        finally:
            con.close()

    def _note(self) -> None:
        from . import ports
        data = self._body()
        text = str(data.get("text") or "").strip()
        if not text:
            raise ValueError("缺少 text")
        con = self._con()
        try:
            r = ports.note(con, self.cfg, text=text,
                           role=str(data.get("role") or "user"),
                           source=data.get("source"),
                           session=data.get("session"),
                           attachments=(data.get("attach") or data.get("attachments") or None))
            self._send(200, {"ok": True, "note": r})
        finally:
            con.close()

    def _context(self) -> None:
        from . import llm, ports
        data = self._body()
        text = str(data.get("text") or "").strip()
        if not text:
            raise ValueError("缺少 text")
        con = self._con()
        try:
            provider = llm.build(self.cfg, force_offline=bool(data.get("offline")))
            r = ports.build_context(con, self.cfg, provider, text,
                                    source=data.get("source"),
                                    session=data.get("session"))
            self._send(200, {"ok": True, "context": r})
        finally:
            con.close()

    def _daily(self) -> None:
        from . import daily, llm
        data = self._body()
        con = self._con()
        try:
            provider = llm.build(self.cfg, force_offline=bool(data.get("offline")))
            limit = data.get("limit")
            r = daily.run(con, self.cfg, provider,
                          limit=int(limit) if limit is not None else None)
            self._send(200 if r.get("ok") else 400, {"ok": bool(r.get("ok")), "daily": r})
        finally:
            con.close()


def make_server(db_path: Path, cfg, *, host: str = "127.0.0.1",
                port: int = 8765) -> ThreadingHTTPServer:
    """建一个 HTTP 服务（不启动）。端口给 0 时由系统挑（测试用）。"""
    handler = type("Handler", (_Handler,), {"db_path": Path(db_path), "cfg": cfg})
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    return srv


def serve_in_thread(db_path: Path, cfg, *, host: str = "127.0.0.1",
                    port: int = 8765) -> tuple[ThreadingHTTPServer, threading.Thread, str]:
    """后台起服务，返回 (server, thread, 实际地址)。调用方负责 shutdown。"""
    srv = make_server(db_path, cfg, host=host, port=port)
    th = threading.Thread(target=srv.serve_forever, daemon=True, name="pmem-http")
    th.start()
    host_, port_ = srv.server_address[0], srv.server_address[1]
    return srv, th, f"http://{host_}:{port_}"
