"""Verify the daily brief on POSTGRES, the backend production runs.

The unit tests exercise the SQLite adapter, which is permissive: it parses any ISO-looking text
into a datetime and will take a string where a date belongs. asyncpg will not. This builds a
throwaway Postgres from the real migration chain (so migration 023 is proven to apply), runs the
real service against it, and asserts the behaviour that depends on strict typing: DATE and
TIMESTAMPTZ parameters, JSONB, UUID, ON CONFLICT upsert, the event_type CHECK constraint, and
that a workspace purge actually removes every brief table's rows.

Synthetic data only; the container is removed afterwards. Never points at production.

Usage:  python scripts/verify_brief_postgres.py        (needs Docker and pgvector/pgvector:pg16)
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, BACKEND)

C, PORT, DBN = "foundry_brief_pg_verify", "55433", "scratch"
os.environ["DATABASE_BACKEND"] = "postgres"
os.environ["DATABASE_URL"] = f"postgresql://postgres:x@localhost:{PORT}/{DBN}"
os.environ["ENABLE_LOCAL_REPOS"] = ""

_fail: list[str] = []


def check(label: str, got, want) -> None:
    ok = got == want
    print(f"[{'PASS' if ok else 'FAIL'}] {label}" + ("" if ok else f"   got={got!r} want={want!r}"))
    if not ok:
        _fail.append(label)


def uid(i: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"brief-pg-{i}"))


def psql(sql: str | None = None, stdin: str | None = None) -> str:
    cmd = ["docker", "exec", "-i", C, "psql", "-U", "postgres", "-d", DBN, "-v", "ON_ERROR_STOP=1", "-q", "-tA"]
    cmd += ["-c", sql] if sql else []
    p = subprocess.run(cmd, input=stdin.encode("utf-8") if stdin else None, capture_output=True, timeout=180)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.decode("utf-8", "replace")[-500:])
    return p.stdout.decode("utf-8", "replace")


WS_A, U_A, WS_B, U_B = uid("wsA"), uid("uA"), uid("wsB"), uid("uB")


async def main() -> int:
    from app.db.postgres import close_pool, get_pool
    from app.services import brief_service as svc
    from app.services import workspace_domain

    pool = await get_pool()
    async with pool.acquire() as c:
        check("connected to the throwaway database, not production", await c.fetchval("SELECT current_database()"), DBN)

    now = datetime.now(timezone.utc)
    kw = dict(use_llm=False, now=now, local_date=now.date().isoformat())

    b = await svc.get_or_create_brief(WS_A, U_A, **kw)
    needs = {i["id"] for s in b["sections"] if s["key"] == "needs" for i in s["items"]}
    check("overdue, blocked, stale and project signals come out of real Postgres rows",
          {f"task_overdue:{uid('t1')}", f"task_blocked:{uid('t3')}", f"task_stale:{uid('p1')}", f"project_empty:{uid('p2')}"} <= needs, True)
    stale = next(i for s in b["sections"] for i in s["items"] if i["id"] == f"task_stale:{uid('p1')}")
    check("stale grouping is exact", stale["text"], "6 tasks in Pricing haven't moved in 14+ days (oldest: 20 days)")
    check("brief identity (a real UUID) and day", (len(b["id"]), b["brief_date"]), (36, now.date().isoformat()))
    check("memory arrives through the Memory & Knowledge facade",
          any("Raising a seed round" in i["text"] for s in b["sections"] if s["key"] == "remembered" for i in s["items"]), True)

    again = await svc.get_or_create_brief(WS_A, U_A, **kw)
    check("second open returns the same stored brief", (again["id"], again["created_at"]), (b["id"], b["created_at"]))
    throttled = await svc.get_or_create_brief(WS_A, U_A, refresh=True, **{**kw, "now": now + timedelta(seconds=10)})
    check("refresh inside a minute is throttled", throttled["throttled"], True)
    async with pool.acquire() as c:
        before = await c.fetchval("SELECT count(*) FROM brief_runs")
    await svc.record_event(WS_A, U_A, b["id"], "viewed")
    regen = await svc.get_or_create_brief(WS_A, U_A, refresh=True, **{**kw, "now": now + timedelta(minutes=5)})
    async with pool.acquire() as c:
        after = await c.fetchval("SELECT count(*) FROM brief_runs")
        ev = await c.fetchval("SELECT count(*) FROM brief_events WHERE brief_id=$1", b["id"])
    check("refresh after a minute upserts in place: same id, same row count, events kept",
          (regen["id"], before, after, ev), (b["id"], 1, 1, 1))

    check("an event for someone else's brief is refused", await svc.record_event(WS_B, U_B, b["id"], "viewed"), False)
    task = await svc.create_task_from_item(WS_A, U_A, b["id"], f"task_stale:{uid('p1')}")
    check("a suggestion becomes a real task", task is not None and task["title"].startswith("Triage the 6 idle tasks in Pricing"), True)
    async with pool.acquire() as c:
        row = await c.fetchrow("SELECT status, source, user_id::text AS u FROM tasks WHERE id=$1::uuid", task["id"])
    check("the task is stored with source 'brief' for the right user", (row["status"], row["source"], row["u"]), ("todo", "brief", U_A))
    check("another user cannot turn A's suggestion into a task",
          await svc.create_task_from_item(WS_B, U_B, b["id"], f"task_stale:{uid('p1')}"), None)

    try:
        async with pool.acquire() as c:
            await c.execute("INSERT INTO brief_events (brief_id, workspace_id, user_id, event_type) "
                            "VALUES ($1::uuid, $2::uuid, $3::uuid, 'teleported')", b["id"], WS_A, U_A)
        rejected = False
    except Exception:
        rejected = True
    check("the database itself refuses an unknown event_type", rejected, True)

    other = await svc.get_or_create_brief(WS_B, U_B, **kw)
    check("a user with no data gets a setup checklist", (other["next_actions"], len(other["setup"]) >= 2), ([], True))

    plan = await workspace_domain.purge(WS_A, dry_run=True)
    # purge_tables reports only tables that have rows: {"tables_cleared": [...], "rows_per_table": {table: n}}.
    per = plan["rows_per_table"]
    check("a purge dry-run reports the exact brief rows it would clear (1 brief, 2 events: viewed + task_created)",
          (per.get("brief_runs"), per.get("brief_events"), "brief_sources" in per), (1, 2, False))
    await workspace_domain.purge(WS_A, dry_run=False)
    async with pool.acquire() as c:
        left = [await c.fetchval(f"SELECT count(*) FROM {t} WHERE workspace_id=$1::uuid", WS_A)
                for t in ("brief_runs", "brief_events", "brief_sources", "tasks")]
    check("after a real purge no brief or task row remains for the workspace", left, [0, 0, 0, 0])
    async with pool.acquire() as c:
        check("and the other workspace's brief is untouched",
              await c.fetchval("SELECT count(*) FROM brief_runs WHERE workspace_id=$1::uuid", WS_B), 1)
    await close_pool()
    return 0


def seed_sql() -> str:
    s = []
    for ws, u, em in ((WS_A, U_A, "a@brief.test"), (WS_B, U_B, "b@brief.test")):
        s.append(f"INSERT INTO workspaces (id,name,owner_id) VALUES ('{ws}','w','{u}');")
        s.append(f"INSERT INTO users (id,email,workspace_id) VALUES ('{u}','{em}','{ws}');")
    for pid, title in (("p1", "Pricing"), ("p2", "Launch")):
        s.append(f"INSERT INTO projects (id,workspace_id,user_id,title,status) VALUES ('{uid(pid)}','{WS_A}','{U_A}','{title}','active');")

    def t(i, status="todo", due=None, upd=1, project=None):
        d = f"(now()::date - {due})" if due is not None else "NULL"
        proj = f"'{uid(project)}'" if project else "NULL"
        return ("INSERT INTO tasks (id,workspace_id,user_id,title,status,priority,project_id,due_date,created_at,updated_at) "
                f"VALUES ('{uid('t' + str(i))}','{WS_A}','{U_A}','Task {i}','{status}','medium',{proj},{d},"
                f"now() - interval '{upd + 1} days', now() - interval '{upd} days');")
    s += [t(1, due=7), t(2, due=2), t(3, status="blocked", upd=5)]
    s += [t(10 + i, project="p1", upd=20) for i in range(6)]
    s += [t(30 + i, status="completed", upd=2) for i in range(2)]
    s.append(f"INSERT INTO activity_events (workspace_id,user_id,type,title,created_at) VALUES ('{WS_A}','{U_A}','task_created','x', now() - interval '1 day');")
    mem = json.dumps([{"text": "Raising a seed round in Q1", "source": "user_stated",
                       "created_at": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()}])
    s.append(f"INSERT INTO agent_memory (workspace_id,user_id,content) VALUES ('{WS_A}','{U_A}','{mem}'::jsonb);")
    return "\n".join(s)


if __name__ == "__main__":
    subprocess.run(["docker", "rm", "-f", C], capture_output=True)
    subprocess.run(["docker", "run", "-d", "--rm", "--name", C, "-e", "POSTGRES_PASSWORD=x", "-e", f"POSTGRES_DB={DBN}",
                    "-p", f"{PORT}:5432", "pgvector/pgvector:pg16"], check=True, capture_output=True)
    code = 1
    try:
        for _ in range(60):
            if subprocess.run(["docker", "exec", C, "pg_isready", "-U", "postgres", "-d", DBN], capture_output=True).returncode == 0:
                break
            time.sleep(1)
        time.sleep(2)
        mig = os.path.join(BACKEND, "migrations")
        for ln in open(os.path.join(mig, "order.txt"), encoding="utf-8"):
            f = ln.strip()
            if f and not f.startswith("#"):
                psql(stdin=open(os.path.join(mig, f), encoding="utf-8").read())
        print("all migrations applied, including 023_daily_brief.sql")
        psql(stdin=seed_sql())
        code = asyncio.run(main())
    finally:
        subprocess.run(["docker", "rm", "-f", C], capture_output=True)
    print()
    print("FAILED: " + ", ".join(_fail) if _fail else "ALL CHECKS PASSED on Postgres.")
    sys.exit(1 if _fail or code else 0)
