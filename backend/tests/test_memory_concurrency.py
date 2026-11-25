"""
Concurrent memory appends must not lose entries.

`append_memory_entry` used to do SELECT -> mutate in Python -> UPSERT as three
separate round trips. Under concurrency two writers read the same array and the
second UPSERT overwrote the first, silently dropping a provenance-tagged entry.
This matters now because Stage 5 adds a second memory writer (compaction) to the
existing one (conversation digests + the confirm-gated memory_write tool).

Default: SQLite (the desktop backend), no external services:
    python -m unittest tests.test_memory_concurrency -v

Postgres: point DATABASE_URL at a THROWAWAY database (never production -- this
test deletes the agent_memory row for its own fixed workspace) and run:
    FOUNDRY_TEST_BACKEND=postgres DATABASE_URL=... python -m unittest tests.test_memory_concurrency -v
"""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

WS = "eeeeeeee-2222-0000-0000-00000000000a"
USER = "eeeeeeee-2222-0000-0000-000000000001"


class TestConcurrentAppend(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Select the pool explicitly and patch it into memory_tool. app.db.postgres
        # reads DATABASE_BACKEND once at import, so relying on the environment makes
        # this test depend on which module another test happened to import first
        # (it errored with ConnectionRefused when run after the agent-loop tests).
        self.pg = os.environ.get("FOUNDRY_TEST_BACKEND") == "postgres"
        if self.pg:
            from app.db.postgres import get_pool
            self.pool = await get_pool()
        else:
            from app.db.sqlite import get_sqlite_pool
            os.environ["SQLITE_DB_PATH"] = os.path.join(
                tempfile.mkdtemp(prefix="foundry_memrace_"), "race.db")
            self.pool = await get_sqlite_pool()
        self._patch = patch("app.services.memory_tool.get_pool", AsyncMock(return_value=self.pool))
        self._patch.start()
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO workspaces (id,name,owner_id) VALUES ($1,$2,$3) "
                "ON CONFLICT (id) DO NOTHING", WS, "race", USER)
            await conn.execute(
                "INSERT INTO users (id,email,workspace_id) VALUES ($1,$2,$3) "
                "ON CONFLICT (id) DO NOTHING", USER, "race@verify.test", WS)
            await conn.execute(
                "DELETE FROM agent_memory WHERE workspace_id=$1 AND user_id=$2", WS, USER)

    async def asyncTearDown(self):
        self._patch.stop()
        if self.pg:
            from app.db.postgres import close_pool
            await close_pool()
        else:
            from app.db.sqlite import close_sqlite_pool
            await close_sqlite_pool()

    async def _stored(self) -> list[dict]:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT content FROM agent_memory WHERE workspace_id=$1 AND user_id=$2", WS, USER)
        raw = row["content"]
        return raw if isinstance(raw, list) else json.loads(raw)

    async def test_no_lost_updates_under_concurrency(self):
        from app.services.memory_tool import append_memory_entry
        n = 40
        await asyncio.gather(*(
            append_memory_entry(WS, USER, f"fact-{i}", source="user_stated") for i in range(n)
        ))
        texts = {e["text"] for e in await self._stored()}
        missing = sorted(set(f"fact-{i}" for i in range(n)) - texts)
        self.assertEqual(missing, [], f"{len(missing)}/{n} concurrent appends were lost: {missing[:8]}")

    async def test_cap_keeps_newest_and_never_exceeds_limit(self):
        from app.services import memory_tool
        n = memory_tool.MAX_MEMORY_ENTRIES + 15
        for i in range(n):  # sequential: isolates cap behaviour from the race
            await memory_tool.append_memory_entry(WS, USER, f"seq-{i}", source="user_stated")
        stored = await self._stored()
        self.assertLessEqual(len(stored), memory_tool.MAX_MEMORY_ENTRIES)
        self.assertEqual(stored[-1]["text"], f"seq-{n-1}", "newest entry must survive the cap")


if __name__ == "__main__":
    unittest.main()
