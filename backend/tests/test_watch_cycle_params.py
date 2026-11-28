"""
The watch loop's "which watches are due?" query must bind its cutoff as the type the driver demands.

asyncpg types `$1::timestamptz` as a timestamp and refuses a string for it. The loop used to pass
`cutoff.isoformat()`, so on Postgres every background tick raised "expected a datetime.date or
datetime.datetime instance, got 'str'" (logged as watch_loop_tick_failed) and watches only ever ran
when forced by hand. SQLite has no datetime type and compares text, so it still needs the string.

These tests use fake connections that tell the two backends apart the way the code does
(asyncpg connections have `.transaction`; the SQLite adapter's do not), and a real-Postgres check
lives in the CI backend job's server log, which must not contain watch_loop_tick_failed.

Run:  python -m unittest tests.test_watch_cycle_params -v
"""
from __future__ import annotations

import asyncio
import unittest
from datetime import datetime
from unittest.mock import patch

from app.services import watch_service


class _Conn:
    def __init__(self, postgres_like: bool):
        self.calls: list[tuple] = []
        if postgres_like:
            self.transaction = lambda: None          # asyncpg connections have this

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        return []


class _Acquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False


class _Pool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return _Acquire(self.conn)


async def _cycle(conn, force=False):
    async def get_pool():
        return _Pool(conn)
    with patch.object(watch_service, "get_pool", get_pool):
        return await watch_service.run_watch_check_cycle(force=force)


class TestDueWatchCutoff(unittest.TestCase):
    def test_postgres_receives_a_datetime_not_a_string(self):
        conn = _Conn(postgres_like=True)
        asyncio.run(_cycle(conn))
        (sql, args), = conn.calls
        self.assertIn("$1::timestamptz", sql)
        self.assertIsInstance(args[0], datetime, f"asyncpg refuses {type(args[0]).__name__} for timestamptz")
        self.assertIsNotNone(args[0].tzinfo)

    def test_sqlite_still_receives_an_iso_string(self):
        conn = _Conn(postgres_like=False)
        asyncio.run(_cycle(conn))
        (sql, args), = conn.calls
        self.assertIsInstance(args[0], str)
        self.assertEqual(datetime.fromisoformat(args[0]).tzinfo is not None, True)

    def test_a_forced_cycle_binds_no_cutoff_at_all(self):
        for pg in (True, False):
            conn = _Conn(postgres_like=pg)
            asyncio.run(_cycle(conn, force=True))
            (sql, args), = conn.calls
            self.assertEqual(args, ())


if __name__ == "__main__":
    unittest.main()
