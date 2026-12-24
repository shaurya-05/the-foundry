"""Seed a realistic DEMO workspace on a LOCAL (SQLite) backend, for demos and end-to-end checks.

Fictional data only: an operator running three ventures, with the kinds of mess a real one has:
deadlines already missed, work blocked on a third party, piles of tasks nobody touched, a
competitor move a watch found, a few remembered decisions. Dates are relative to today, so the
brief it produces is always about "this week".

It talks to a running backend (registers the account over HTTP, exactly like a user) and then
writes the demo rows straight into that backend's SQLite file. It refuses to run against anything
that is not a local SQLite database: seeding a hosted database with a fictional operator would
be a bug, not a feature.

Usage:
    # terminal 1: a local SQLite backend (see docs for the env), e.g. on port 8010
    python scripts/seed_demo_workspace.py --api http://localhost:8010 --db path/to/foundry.db [--repo C:\\code\\project]

Re-runnable: it clears its own previous rows first. Prints the demo login (email + a fixed local
password) on stdout. The account only exists in the local database you point it at.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

EMAIL = "maya@demo.found3ry.test"
PASSWORD = "demo-operator-2026"
NAME = "Maya Chen"
NOW = datetime.now(timezone.utc)


def ts(days: float = 0, hours: float = 0) -> str:
    return (NOW - timedelta(days=days, hours=hours)).strftime("%Y-%m-%d %H:%M:%S")


def day(offset: int) -> str:
    return (NOW + timedelta(days=offset)).strftime("%Y-%m-%d")


def call(api: str, path: str, body: dict | None = None, token: str | None = None, method: str | None = None):
    req = urllib.request.Request(api + path, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})},
                                 method=method or ("POST" if body is not None else "GET"))
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, {"detail": e.read().decode("utf-8", "replace")[:300]}


def login_or_register(api: str) -> str:
    code, body = call(api, "/api/auth/register", {"email": EMAIL, "password": PASSWORD, "display_name": NAME})
    if code == 200 and body.get("access_token"):
        return body["access_token"]
    code, body = call(api, "/api/auth/login", {"email": EMAIL, "password": PASSWORD})
    if code != 200 or not body.get("access_token"):
        raise SystemExit(f"could not register or log in the demo account: {code} {body}")
    return body["access_token"]


def seed(db: sqlite3.Connection, ws: str, user: str) -> dict:
    cur = db.cursor()
    for table in ("brief_events", "brief_runs", "brief_sources", "tasks", "projects", "ventures", "watches",
                  "activity_events", "agent_memory"):
        cur.execute(f"DELETE FROM {table} WHERE workspace_id=?", (ws,))

    for name, slug, desc in (("Lumen", "lumen", "Invoicing for design studios (B2B SaaS)"),
                             ("Hearth", "hearth", "Home goods, direct to consumer"),
                             ("Northwind", "northwind", "Brand and product design studio")):
        cur.execute("INSERT INTO ventures (id, workspace_id, name, slug, status, description) VALUES (?,?,?,?, 'active', ?)",
                    (str(uuid.uuid4()), ws, name, slug, desc))

    proj = {}
    for key, title in (("pricing", "Lumen: pricing page"), ("launch", "Hearth: holiday launch"),
                       ("reports", "Northwind: Q4 client reports"), ("investor", "Lumen: investor update")):
        proj[key] = str(uuid.uuid4())
        cur.execute("INSERT INTO projects (id, workspace_id, user_id, title, status) VALUES (?,?,?,?, 'active')",
                    (proj[key], ws, user, title))

    def task(title, status="todo", project=None, due=None, idle=1.0, priority="medium"):
        cur.execute("INSERT INTO tasks (id, workspace_id, user_id, title, status, priority, project_id, due_date, source, "
                    "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?, 'manual', ?, ?)",
                    (str(uuid.uuid4()), ws, user, title, status, priority, proj.get(project) if project else None,
                     due, ts(idle + 30), ts(idle)))

    task("Ship the new pricing page", "in_progress", "pricing", day(-7), idle=2)
    task("Send Hearth supplier purchase order", "todo", "launch", day(-2), idle=4, priority="high")
    task("Go live on Stripe billing", "blocked", "pricing", None, idle=9)
    task("Draft the Acme Q4 client report", "in_progress", "reports", day(2), idle=1)
    for i, t in enumerate(("Photograph the candle range", "Write the launch email", "Book the pop-up venue",
                           "Order gift packaging samples", "Update the shipping policy", "Brief the paid-social freelancer",
                           "Set up the holiday discount codes")):
        task(t, "todo", "launch", None, idle=18 + i * 3)
    for i, t in enumerate(("Renew the domain portfolio", "Reply to the accountant", "Clean up the shared drive",
                           "Review the old contractor agreements", "Archive the 2024 invoices")):
        task(t, "todo", None, None, idle=25 + i * 8)
    for i, t in enumerate(("Publish the case study", "Fix the invoice PDF footer", "Send the studio newsletter")):
        task(t, "completed", "pricing", None, idle=1 + i * 2)
    for i, t in enumerate(("Update the brand guidelines", "Onboard the new designer")):
        task(t, "completed", "reports", None, idle=9 + i)

    cur.execute("INSERT INTO watches (id, workspace_id, user_id, query, pending_notice, notice_at, last_checked_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (str(uuid.uuid4()), ws, user, "competitor pricing for studio invoicing tools",
                 "FreshBooks added a studio plan at 19 dollars a month", ts(0.5), ts(0.5)))
    cur.execute("INSERT INTO activity_events (workspace_id, user_id, type, title, created_at) VALUES (?,?, 'task_completed', ?, ?)",
                (ws, user, "Task completed: Publish the case study", ts(1)))
    # A demo account is new, so it would get the free plan's 25-message cap and stop mid-presentation.
    cur.execute("UPDATE workspaces SET plan='growth' WHERE id=?", (ws,))
    cur.execute("DELETE FROM usage_tracking WHERE workspace_id=?", (ws,))
    memory = [
        {"text": "Raising a seed round in Q1, aiming to close by the end of March", "source": "user_stated", "created_at": NOW.__sub__(timedelta(days=2)).isoformat()},
        {"text": "Decided to delay the Hearth launch until the supplier purchase order ships", "source": "conversation_digest", "created_at": (NOW - timedelta(days=5)).isoformat()},
        {"text": "Prefers short briefs with no filler", "source": "user_stated", "created_at": (NOW - timedelta(days=12)).isoformat()},
    ]
    cur.execute("INSERT INTO agent_memory (workspace_id, user_id, content) VALUES (?,?,?)", (ws, user, json.dumps(memory)))
    db.commit()
    return {"ventures": 3, "projects": len(proj), "tasks": cur.execute("SELECT count(*) FROM tasks WHERE workspace_id=?", (ws,)).fetchone()[0]}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--api", default="http://localhost:8010")
    ap.add_argument("--db", required=True, help="the SQLite file the running backend uses")
    ap.add_argument("--repo", help="a local git repo folder to point the brief at")
    a = ap.parse_args()

    if not any(h in a.api for h in ("localhost", "127.0.0.1")):
        raise SystemExit("refusing: the demo seeder only runs against a local backend")
    if not os.path.isfile(a.db):
        raise SystemExit(f"not a SQLite file: {a.db}")

    token = login_or_register(a.api)
    db = sqlite3.connect(a.db, timeout=30)
    # The schema's defaults call functions the app's own SQLite adapter registers; a bare connection lacks them.
    db.create_function("gen_random_uuid", 0, lambda: str(uuid.uuid4()))
    db.create_function("now", 0, lambda: datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
    try:
        row = db.execute("SELECT id, workspace_id FROM users WHERE email=?", (EMAIL,)).fetchone()
        user, ws = row
        # A local demo account can never receive a verification email; the "please verify" banner on
        # stage would tell the audience the product is half-built. Local, fictional, and this script
        # refuses any non-local backend above.
        db.execute("UPDATE users SET email_verified=1 WHERE id=?", (user,))
        counts = seed(db, ws, user)
    finally:
        db.close()
    if a.repo:
        code, body = call(a.api, "/api/brief/sources", {"repos": [a.repo]}, token, method="PUT")
        if code != 200:
            print(f"warning: could not add the repo: {body}", file=sys.stderr)
    print(json.dumps({"seeded": counts, "login": {"email": EMAIL, "password": PASSWORD}}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
