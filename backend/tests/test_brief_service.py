"""
The brief service and its HTTP routes, against a real SQLite database (the desktop backend).

Covers what the unit tests cannot: that the SQL is portable, that a brief is generated once per
day and kept, that one user can never see or act on another's brief, that a suggestion becomes a
real task, that a memory failure cannot fail the brief, and that the local-repo source is gated.

Run:  python -m unittest tests.test_brief_service -v
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx

from app.services import brief_service as svc

NOW = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)
WS_A, U_A = "aaaaaaaa-0000-0000-0000-00000000000a", "aaaaaaaa-0000-0000-0000-000000000001"
WS_B, U_B = "bbbbbbbb-0000-0000-0000-00000000000b", "bbbbbbbb-0000-0000-0000-000000000001"
WS_C, U_C = "cccccccc-0000-0000-0000-00000000000c", "cccccccc-0000-0000-0000-000000000001"   # brand new, no data


def ts(days_ago: float) -> str:
    return (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")


class DbCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        os.environ["SQLITE_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="foundry_brief_"), "b.db")
        from app.db.sqlite import get_sqlite_pool
        self.pool = await get_sqlite_pool()
        self.patches = [patch("app.services.brief_service.get_pool", AsyncMock(return_value=self.pool)),
                        patch("app.services.memory_tool.get_pool", AsyncMock(return_value=self.pool)),
                        patch.dict(os.environ, {"ENABLE_LOCAL_REPOS": "", "BRIEF_GIT_REPOS": ""})]
        for p in self.patches:
            p.start()
        await self.seed()

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()
        from app.db.sqlite import close_sqlite_pool
        await close_sqlite_pool()

    async def x(self, sql, *args):
        async with self.pool.acquire() as c:
            return await c.execute(sql, *args)

    async def q(self, sql, *args):
        async with self.pool.acquire() as c:
            return [dict(r) for r in await c.fetch(sql, *args)]

    async def seed(self):
        for ws, u, em in ((WS_A, U_A, "a@brief.test"), (WS_B, U_B, "b@brief.test"), (WS_C, U_C, "c@brief.test")):
            await self.x("INSERT INTO workspaces (id,name,owner_id) VALUES ($1,$2,$3)", ws, "w", u)
            await self.x("INSERT INTO users (id,email,workspace_id) VALUES ($1,$2,$3)", u, em, ws)
        await self.x("INSERT INTO projects (id,workspace_id,user_id,title,status) VALUES ('p1',$1,$2,'Pricing','active')", WS_A, U_A)
        await self.x("INSERT INTO projects (id,workspace_id,user_id,title,status) VALUES ('p2',$1,$2,'Launch','active')", WS_A, U_A)

        def t(i, status="todo", due=None, upd=1, project=None, prio="medium"):
            return ("INSERT INTO tasks (id,workspace_id,user_id,title,status,priority,project_id,due_date,created_at,updated_at) "
                    "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)",
                    (f"t{i}", WS_A, U_A, f"Task {i}", status, prio, project, due, ts(upd + 1), ts(upd)))
        rows = [t(1, due="2026-11-20"), t(2, due="2026-11-25", prio="high"), t(3, status="blocked", upd=5)]
        rows += [t(10 + i, project="p1", upd=20) for i in range(6)]
        rows += [t(30 + i, status="completed", upd=2) for i in range(2)]
        for sql, args in rows:
            await self.x(sql, *args)
        await self.x("INSERT INTO watches (id,workspace_id,user_id,query,pending_notice) VALUES ('w1',$1,$2,'competitor pricing','Acme cut prices 20%')", WS_A, U_A)
        await self.x("INSERT INTO activity_events (workspace_id,user_id,type,title,created_at) VALUES ($1,$2,'task_created','x',$3)", WS_A, U_A, ts(1))
        await self.x("INSERT INTO ventures (id,workspace_id,name) VALUES ('v1',$1,'Alpha'),('v2',$1,'Beta')", WS_A)
        mem = json.dumps([{"text": "Raising a seed round in Q1", "source": "user_stated", "created_at": (NOW - timedelta(days=1)).isoformat()}])
        await self.x("INSERT INTO agent_memory (workspace_id,user_id,content) VALUES ($1,$2,$3)", WS_A, U_A, mem)

    async def brief(self, ws=WS_A, u=U_A, **kw):
        kw.setdefault("use_llm", False)
        kw.setdefault("now", NOW)
        kw.setdefault("local_date", "2026-11-27")
        return await svc.get_or_create_brief(ws, u, **kw)


class TestGeneration(DbCase):
    async def test_the_brief_is_built_from_the_real_rows(self):
        b = await self.brief()
        needs = {i["id"] for s in b["sections"] if s["key"] == "needs" for i in s["items"]}
        self.assertTrue({"task_overdue:t1", "task_overdue:t2", "task_blocked:t3", "watch_notice:w1",
                         "task_stale:p1", "project_empty:p2"} <= needs, needs)
        self.assertEqual(b["generated_by"], "deterministic")
        self.assertEqual(b["brief_date"], "2026-11-27")
        stale = next(i for s in b["sections"] for i in s["items"] if i["id"] == "task_stale:p1")
        self.assertEqual(stale["text"], "6 tasks in Pricing haven't moved in 14+ days (oldest: 20 days)")

    async def test_every_source_is_read_and_the_page_says_what_it_covers(self):
        b = await self.brief()
        c = b["coverage"]
        self.assertIn("11 tasks", c["sources"])
        self.assertIn("2 projects", c["sources"])
        self.assertIn("1 memories", c["sources"])
        self.assertIn("1 watches", c["sources"])
        self.assertEqual(c["counts"]["ventures"], 2)
        self.assertTrue(any("not connected yet" in n for n in c["not_connected"]))
        remembered = next(s for s in b["sections"] if s["key"] == "remembered")["items"]
        self.assertIn("Raising a seed round in Q1", remembered[0]["text"])
        moving = next(s for s in b["sections"] if s["key"] == "moving")["items"]
        self.assertIn("Completed 2 tasks in the last 7 days", moving[0]["text"])

    async def test_the_brief_is_stored_with_how_it_was_made(self):
        b = await self.brief()
        rows = await self.q("SELECT source, signal_count, generation_ms, brief_date FROM brief_runs WHERE id=$1", b["id"])
        self.assertEqual(rows[0]["source"], "deterministic")
        self.assertGreater(rows[0]["signal_count"], 5)
        self.assertEqual(str(rows[0]["brief_date"])[:10], "2026-11-27")   # the adapter parses ISO text into a datetime

    async def test_a_memory_failure_cannot_fail_the_brief(self):
        with patch("app.services.memory_knowledge.read_memory_entries", AsyncMock(side_effect=RuntimeError("boom"))):
            b = await self.brief()
        self.assertTrue(b["next_actions"])
        self.assertEqual(next(s for s in b["sections"] if s["key"] == "remembered")["items"], [])

    async def test_a_brand_new_user_gets_a_setup_checklist_not_an_empty_page(self):
        b = await self.brief(WS_C, U_C)
        self.assertIn("I don't know your work yet", b["headline"])
        self.assertEqual(b["next_actions"], [])
        self.assertGreaterEqual(len(b["setup"]), 2)


class TestOncePerDay(DbCase):
    async def test_second_open_returns_the_same_brief_without_regenerating(self):
        first = await self.brief()
        with patch.object(svc, "_generate", AsyncMock(side_effect=AssertionError("regenerated"))):
            second = await self.brief()
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(first["headline"], second["headline"])
        self.assertEqual(len(await self.q("SELECT id FROM brief_runs")), 1)

    async def test_refresh_inside_a_minute_is_throttled(self):
        first = await self.brief()
        again = await self.brief(refresh=True, now=NOW + timedelta(seconds=20))
        self.assertTrue(again["throttled"])
        self.assertEqual(first["id"], again["id"])

    async def test_refresh_after_a_minute_regenerates_in_place_and_keeps_its_events(self):
        first = await self.brief()
        await svc.record_event(WS_A, U_A, first["id"], "viewed")
        await self.x("UPDATE tasks SET status='completed', updated_at=$1 WHERE id='t1'", ts(0))
        again = await self.brief(refresh=True, now=NOW + timedelta(minutes=5))
        self.assertFalse(again["throttled"])
        self.assertEqual(first["id"], again["id"])                         # same row, so history survives
        ids = {i["id"] for s in again["sections"] for i in s["items"]}
        self.assertNotIn("task_overdue:t1", ids)                           # the new state is reflected
        self.assertEqual(len(await self.q("SELECT id FROM brief_events WHERE brief_id=$1", first["id"])), 1)

    async def test_choosing_a_repo_defeats_the_throttle_but_only_once(self):
        # Found by using it: a new user adds a repo and the page kept showing "none chosen" because the
        # brief had been generated seconds earlier and the refresh was throttled.
        import subprocess
        repo = tempfile.mkdtemp(prefix="foundry_brief_repo3_")
        env = {**os.environ, "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@x.test", "GIT_COMMITTER_NAME": "T",
               "GIT_COMMITTER_EMAIL": "t@x.test", "GIT_COMMITTER_DATE": (NOW - timedelta(days=3)).isoformat(),
               "GIT_AUTHOR_DATE": (NOW - timedelta(days=3)).isoformat()}
        subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True, capture_output=True)
        open(os.path.join(repo, "a.txt"), "w").write("x")
        subprocess.run(["git", "-C", repo, "add", "-A"], check=True, capture_output=True, env=env)
        subprocess.run(["git", "-C", repo, "commit", "-q", "-m", "c"], check=True, capture_output=True, env=env)

        first = await self.brief()
        self.assertEqual(first["coverage"]["repos_read"], [])
        with patch.dict(os.environ, {"ENABLE_LOCAL_REPOS": "1"}):
            await svc.set_sources(WS_A, U_A, [repo], now=NOW + timedelta(seconds=10))
            after = await self.brief(refresh=True, now=NOW + timedelta(seconds=20))      # still inside the minute
            self.assertFalse(after["throttled"])
            self.assertEqual(after["coverage"]["repos_read"], [os.path.basename(repo)])
            again = await self.brief(refresh=True, now=NOW + timedelta(seconds=30))      # nothing changed since
            self.assertTrue(again["throttled"])

    async def test_a_new_day_is_a_new_brief_and_an_implausible_date_falls_back_to_utc(self):
        today = await self.brief()
        tomorrow = await self.brief(local_date="2026-11-28")                # client one day ahead: plausible
        absurd = await self.brief(local_date="2030-01-01")                  # not plausible: use UTC's day
        self.assertNotEqual(today["id"], tomorrow["id"])
        self.assertEqual(tomorrow["brief_date"], "2026-11-28")
        self.assertEqual(absurd["id"], today["id"])
        self.assertEqual((await self.brief(local_date="garbage"))["id"], today["id"])


class TestOwnership(DbCase):
    async def test_each_user_gets_only_their_own_data(self):
        a, b = await self.brief(), await self.brief(WS_B, U_B)
        self.assertNotEqual(a["id"], b["id"])
        self.assertEqual([i for s in b["sections"] for i in s["items"] if s["key"] == "needs"], [])
        self.assertNotIn("Task 1", json.dumps(b))

    async def test_another_users_brief_is_a_not_found_for_events_and_tasks(self):
        a = await self.brief()
        self.assertFalse(await svc.record_event(WS_B, U_B, a["id"], "viewed"))
        self.assertIsNone(await svc.create_task_from_item(WS_B, U_B, a["id"], "task_stale:p1"))
        self.assertEqual(await self.q("SELECT id FROM brief_events"), [])
        self.assertEqual(await self.q("SELECT id FROM tasks WHERE source='brief'"), [])

    async def test_same_workspace_different_user_is_still_isolated(self):
        a = await self.brief()
        await self.x("INSERT INTO users (id,email,workspace_id) VALUES ('aaaaaaaa-0000-0000-0000-000000000002','a2@brief.test',$1)", WS_A)
        self.assertFalse(await svc.record_event(WS_A, "aaaaaaaa-0000-0000-0000-000000000002", a["id"], "viewed"))


class TestEvents(DbCase):
    async def test_events_are_recorded_against_the_brief(self):
        b = await self.brief()
        for et in ("viewed", "item_opened", "listened", "dismissed", "refreshed"):
            self.assertTrue(await svc.record_event(WS_A, U_A, b["id"], et, "task_stale:p1"))
        rows = await self.q("SELECT event_type, item_id FROM brief_events WHERE brief_id=$1 ORDER BY created_at", b["id"])
        self.assertEqual(len(rows), 5)
        self.assertEqual(rows[0]["item_id"], "task_stale:p1")

    async def test_an_unknown_event_type_is_refused_by_the_code_and_by_the_database(self):
        b = await self.brief()
        with self.assertRaises(ValueError):
            await svc.record_event(WS_A, U_A, b["id"], "teleported")
        with self.assertRaises(Exception):
            await self.x("INSERT INTO brief_events (brief_id,workspace_id,user_id,event_type) VALUES ($1,$2,$3,'teleported')",
                         b["id"], WS_A, U_A)


class TestSuggestionBecomesATask(DbCase):
    async def test_a_suggestion_with_an_action_creates_a_real_task_and_is_logged(self):
        b = await self.brief()
        task = await svc.create_task_from_item(WS_A, U_A, b["id"], "task_stale:p1")
        self.assertIn("Triage the 6 idle tasks in Pricing", task["title"])
        row = (await self.q("SELECT title, status, source, user_id FROM tasks WHERE id=$1", task["id"]))[0]
        self.assertEqual((row["status"], row["source"], row["user_id"]), ("todo", "brief", U_A))
        self.assertTrue(await self.q("SELECT id FROM activity_events WHERE entity_id=$1", task["id"]))
        ev = await self.q("SELECT event_type, item_id FROM brief_events WHERE brief_id=$1", b["id"])
        self.assertEqual(ev, [{"event_type": "task_created", "item_id": "task_stale:p1"}])

    async def test_items_without_a_task_to_create_return_none(self):
        b = await self.brief()
        self.assertIsNone(await svc.create_task_from_item(WS_A, U_A, b["id"], "task_overdue:t1"))   # no action: do it or re-date it
        self.assertIsNone(await svc.create_task_from_item(WS_A, U_A, b["id"], "nonsense:id"))
        self.assertEqual(await self.q("SELECT id FROM tasks WHERE source='brief'"), [])


class TestLocalRepoSource(DbCase):
    async def test_off_by_default_so_a_hosted_server_cannot_be_used_to_probe_its_disk(self):
        with self.assertRaises(PermissionError):
            await svc.set_sources(WS_A, U_A, ["/etc"])
        self.assertEqual((await svc.get_sources(WS_A, U_A))["local_repos_enabled"], False)

    async def test_a_path_that_is_not_a_repo_is_rejected_with_a_clear_error(self):
        with patch.dict(os.environ, {"ENABLE_LOCAL_REPOS": "1"}):
            with self.assertRaises(ValueError) as cm:
                await svc.set_sources(WS_A, U_A, [tempfile.gettempdir()])
            self.assertIn("Not a git repository", str(cm.exception))

    async def test_a_saved_repo_shows_up_in_the_brief(self):
        import subprocess
        repo = tempfile.mkdtemp(prefix="foundry_brief_repo_")
        env = {**os.environ, "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@x.test", "GIT_COMMITTER_NAME": "T",
               "GIT_COMMITTER_EMAIL": "t@x.test", "GIT_COMMITTER_DATE": (NOW - timedelta(days=45)).isoformat(),
               "GIT_AUTHOR_DATE": (NOW - timedelta(days=45)).isoformat()}
        subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True, capture_output=True)
        open(os.path.join(repo, "a.txt"), "w").write("x")
        subprocess.run(["git", "-C", repo, "add", "-A"], check=True, capture_output=True, env=env)
        subprocess.run(["git", "-C", repo, "commit", "-q", "-m", "old"], check=True, capture_output=True, env=env)
        with patch.dict(os.environ, {"ENABLE_LOCAL_REPOS": "1"}):
            saved = await svc.set_sources(WS_A, U_A, [repo])
            self.assertEqual(len(saved["repos"]), 1)
            b = await self.brief()
        name = os.path.basename(repo)
        needs = {i["id"]: i for s in b["sections"] if s["key"] == "needs" for i in s["items"]}
        self.assertIn(f"repo_silent:{name}", needs)
        self.assertIn("no commits to main in 45 days", needs[f"repo_silent:{name}"]["text"])
        self.assertIn(name, b["coverage"]["repos_read"])
        self.assertIn("1 repos", b["coverage"]["sources"])

    async def test_a_saved_repo_is_ignored_again_if_the_feature_is_turned_off(self):
        repo = tempfile.mkdtemp(prefix="foundry_brief_repo2_")
        import subprocess
        subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True, capture_output=True)
        await self.x("INSERT INTO brief_sources (workspace_id,user_id,repos) VALUES ($1,$2,$3)", WS_A, U_A, json.dumps([repo]))
        b = await self.brief()                                              # ENABLE_LOCAL_REPOS is off
        self.assertEqual(b["coverage"]["repos_read"], [])


class TestModelPassIsOptIn(unittest.TestCase):
    """The rule-based brief is the product; the model pass is a measured, opt-in voice layer."""

    def test_off_by_default_and_on_only_when_asked(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BRIEF_USE_LLM", None)
            self.assertFalse(svc._llm_enabled(None))
        for on in ("1", "true", "YES", "on"):
            with patch.dict(os.environ, {"BRIEF_USE_LLM": on}):
                self.assertTrue(svc._llm_enabled(None), on)
        for off in ("0", "false", "", "no", "garbage"):
            with patch.dict(os.environ, {"BRIEF_USE_LLM": off}):
                self.assertFalse(svc._llm_enabled(None), off)

    def test_an_explicit_choice_beats_the_environment(self):
        with patch.dict(os.environ, {"BRIEF_USE_LLM": "1"}):
            self.assertFalse(svc._llm_enabled(False))
        with patch.dict(os.environ, {"BRIEF_USE_LLM": "0"}):
            self.assertTrue(svc._llm_enabled(True))


class TestPurge(unittest.TestCase):
    def test_every_brief_table_is_purged_with_the_workspace(self):
        from app.services.workspace_domain import TABLES
        names = {t.name for t in TABLES}
        self.assertTrue({"brief_runs", "brief_events", "brief_sources"} <= names,
                        "a workspace deletion would silently leave brief data behind")


class TestRoutes(DbCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        from app.services.identity import AuthContext, require_auth
        from app.main import app
        self.app = app
        self.cur = {"u": (U_A, WS_A, "a@brief.test")}
        app.dependency_overrides[require_auth] = lambda: AuthContext(*self.cur["u"])
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")

    async def asyncTearDown(self):
        self.app.dependency_overrides.clear()
        await self.client.aclose()
        await super().asyncTearDown()

    async def test_today_returns_a_brief_with_an_id_and_speech(self):
        with patch.object(svc, "_llm_enabled", lambda e: False):
            r = await self.client.get("/api/brief/today")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["id"] and body["headline"] and body["speech"].startswith("Here's your brief"))
        self.assertEqual(body["generated_by"], "deterministic")

    async def test_events_validate_and_scope(self):
        with patch.object(svc, "_llm_enabled", lambda e: False):
            bid = (await self.client.get("/api/brief/today")).json()["id"]
        ok = await self.client.post(f"/api/brief/{bid}/events", json={"event_type": "viewed"})
        self.assertEqual((ok.status_code, ok.json()), (200, {"ok": True}))
        self.assertEqual((await self.client.post(f"/api/brief/{bid}/events", json={"event_type": "teleported"})).status_code, 422)
        self.assertEqual((await self.client.post("/api/brief/not-a-uuid/events", json={"event_type": "viewed"})).status_code, 404)
        self.assertEqual((await self.client.post("/api/brief/11111111-1111-1111-1111-111111111111/events",
                                                 json={"event_type": "viewed"})).status_code, 404)
        self.cur["u"] = (U_B, WS_B, "b@brief.test")                       # someone else
        self.assertEqual((await self.client.post(f"/api/brief/{bid}/events", json={"event_type": "viewed"})).status_code, 404)

    async def test_task_from_item_over_http(self):
        with patch.object(svc, "_llm_enabled", lambda e: False):
            bid = (await self.client.get("/api/brief/today")).json()["id"]
        r = await self.client.post(f"/api/brief/{bid}/items/task_stale%3Ap1/task")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Triage", r.json()["title"])
        self.assertEqual((await self.client.post(f"/api/brief/{bid}/items/task_overdue%3At1/task")).status_code, 404)

    async def test_sources_are_forbidden_when_the_feature_is_off(self):
        r = await self.client.put("/api/brief/sources", json={"repos": ["/tmp"]})
        self.assertEqual(r.status_code, 403)
        self.assertEqual((await self.client.get("/api/brief/sources")).json()["local_repos_enabled"], False)

    async def test_sources_reject_a_non_repo_with_400_when_enabled(self):
        with patch.dict(os.environ, {"ENABLE_LOCAL_REPOS": "1"}):
            r = await self.client.put("/api/brief/sources", json={"repos": [tempfile.gettempdir()]})
        self.assertEqual(r.status_code, 400)
        self.assertIn("Not a git repository", r.json()["detail"])


if __name__ == "__main__":
    unittest.main()
