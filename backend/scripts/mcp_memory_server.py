"""MCP server (stdio) over one FOUND3RY user's local memory and workspace.

Lets any MCP-capable AI tool on this machine read what FOUND3RY knows. Read-only unless --allow-write,
and even then writes are stored as "agent_inferred", never as something the founder said.

    python scripts/mcp_memory_server.py --db path/to/foundry.db --email you@example.com [--allow-write]

Speaks newline-delimited JSON-RPC 2.0 as the MCP stdio transport specifies. Logs go to stderr.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime
from pathlib import Path

import structlog

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
structlog.configure(logger_factory=structlog.PrintLoggerFactory(sys.stderr))  # stdout is the protocol

PROTOCOL = "2025-06-18"

TOOLS = [
    {"name": "memory_search", "description": "Search what the founder has told FOUND3RY (decisions, preferences, facts).",
     "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}}}},
    {"name": "workspace_snapshot", "description": "The founder's current ventures, projects, tasks and watches as text.",
     "inputSchema": {"type": "object", "properties": {}}},
]
WRITE_TOOL = {"name": "memory_add", "description": "Store a short durable fact in FOUND3RY's local memory.",
              "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}}


class Server:
    def __init__(self, ctx, allow_write: bool):
        self.ctx, self.allow_write = ctx, allow_write

    def tools(self):
        return TOOLS + ([WRITE_TOOL] if self.allow_write else [])

    async def call(self, name: str, args: dict) -> str:
        from app.services import memory_knowledge, workspace_tool
        from app.services.agent_tools import TOOL_REGISTRY
        if name == "workspace_snapshot":
            snap = await workspace_tool.load_snapshot(self.ctx.workspace_id, self.ctx.user_id)
            return workspace_tool.render_snapshot(snap, datetime.now().astimezone().date())
        if name == "memory_search":
            result = await TOOL_REGISTRY["memory_read"].execute({}, self.ctx)
            if not result.success:
                raise RuntimeError(result.error)
            words = str(args.get("query") or "").lower().split()
            entries = [e for e in result.content if not words or any(w in str(e.get("text", "")).lower() for w in words)]
            limit = max(1, min(int(args.get("limit") or 20), 100))
            return json.dumps([{"text": e.get("text"), "source": e.get("source"), "created_at": e.get("created_at")}
                               for e in entries[-limit:]], ensure_ascii=False)
        if name == "memory_add" and self.allow_write:
            text = str(args.get("text") or "").strip()
            if not text:
                raise ValueError("text is required")
            await memory_knowledge.write_memory(self.ctx.workspace_id, self.ctx.user_id, text[:600], source="agent_inferred")
            return "stored"
        raise ValueError(f"unknown tool: {name}")

    async def handle(self, msg: dict) -> dict | None:
        method, ident = msg.get("method"), msg.get("id")
        if ident is None:  # a notification: never answered
            return None
        ok = lambda result: {"jsonrpc": "2.0", "id": ident, "result": result}
        if method == "initialize":
            return ok({"protocolVersion": msg.get("params", {}).get("protocolVersion") or PROTOCOL,
                       "capabilities": {"tools": {}}, "serverInfo": {"name": "found3ry-memory", "version": "0.1.0"}})
        if method == "ping":
            return ok({})
        if method == "tools/list":
            return ok({"tools": self.tools()})
        if method == "tools/call":
            params = msg.get("params") or {}
            try:
                text = await self.call(params.get("name"), params.get("arguments") or {})
                return ok({"content": [{"type": "text", "text": text}]})
            except Exception as e:
                return ok({"content": [{"type": "text", "text": str(e)[:300]}], "isError": True})
        return {"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": f"method not found: {method}"}}


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", required=True)
    ap.add_argument("--email", required=True)
    ap.add_argument("--allow-write", action="store_true")
    a = ap.parse_args()
    if not os.path.isfile(a.db):
        raise SystemExit(f"not a SQLite file: {a.db}")
    os.environ.update(DATABASE_BACKEND="sqlite", SQLITE_DB_PATH=a.db, CACHE_BACKEND="memory", GRAPH_BACKEND="none")

    from app.db.postgres import close_pool, get_pool
    from app.services import memory_tool  # noqa: F401  (registers memory_read)
    from app.services.agent_tools import ToolContext

    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT id, workspace_id FROM users WHERE email=$1", a.email)
    if not row:
        raise SystemExit(f"no user {a.email!r} in that database")
    server = Server(ToolContext(workspace_id=str(row["workspace_id"]), user_id=str(row["id"])), a.allow_write)

    while True:
        line = await asyncio.to_thread(sys.stdin.buffer.readline)
        if not line:  # the client hung up; the pool's thread would otherwise keep this process alive
            await close_pool()
            return 0
        try:
            reply = await server.handle(json.loads(line))
        except (json.JSONDecodeError, AttributeError):
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        if reply is not None:
            sys.stdout.buffer.write((json.dumps(reply, ensure_ascii=False) + "\n").encode())
            sys.stdout.buffer.flush()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
