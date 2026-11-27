"""Calibrate product_pulse.py against a KNOWN answer.

A metric nobody has checked is a guess with a decimal point. The first hand-run of this
analysis got three things wrong (assistant replies counted as prompts, the migration-seeded
dev account counted as a signup, and QA accounts counted as demand). This builds a
throwaway Postgres, seeds synthetic data whose true answers are known by construction,
runs the pulse's own collect()/findings(), and asserts every number exactly. Synthetic
only: no production data is read or written, and the container is removed afterwards.

Deliberate cases:
  - the migrations' own seeded dev user/workspace/subscription must be EXCLUDED (the
    database really does contain them after migrating);
  - assistant replies must not count as prompts (24 prompts, 24 replies seeded);
  - the top user sends exactly 50% of prompts, so the single-user finding must NOT fire
    (it needs strictly more);
  - a plan row without a Stripe id must not count as revenue;
  - engaged is >=5 (a user with exactly 5 counts);
  - 3 of 10 accounts have QA-style emails: the organic funnel must drop exactly them.

Usage:  python scripts/verify_product_pulse.py
Needs Docker and the pgvector/pgvector:pg16 image.
"""
from __future__ import annotations

import datetime
import os
import subprocess
import sys
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import product_pulse as pp  # noqa: E402

BACKEND = os.path.abspath(os.path.join(HERE, ".."))
MIGRATIONS = os.path.join(BACKEND, "migrations")
C, U, DB = "foundry_pulse_verify", "postgres", "scratch"
_fail: list[str] = []


def check(label: str, got, want) -> None:
    ok = got == want
    print(f"[{'PASS' if ok else 'FAIL'}] {label}" + ("" if ok else f"   got={got!r} want={want!r}"))
    if not ok:
        _fail.append(label)


def uid(kind: str, i: int = 0) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"pulse-verify-{kind}-{i}"))


def psql(sql: str, stdin: str | None = None) -> str:
    cmd = ["docker", "exec", "-i", C, "psql", "-U", U, "-d", DB, "-v", "ON_ERROR_STOP=1", "-q", "-tA"]
    cmd += [] if stdin is not None else ["-c", sql]
    # Bytes in and out: migrations contain non-ASCII (em dashes) and Windows text mode is cp1252.
    p = subprocess.run(cmd, input=stdin.encode("utf-8") if stdin is not None else None,
                       capture_output=True, timeout=180)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.decode("utf-8", "replace").strip()[-600:])
    return p.stdout.decode("utf-8", "replace")


def seed_sql() -> str:
    s = []
    base = "date_trunc('week', now()) - interval '30 weeks'"
    # 10 users, one workspace each. 4 signed up in 2026-04, 3 in 2026-07, 3 in 2026-08. 3 verified.
    # u0-u6 have ordinary emails; u7-u9 have QA-style ones (the heuristic must catch exactly those).
    for i in range(10):
        month = "2026-04-10" if i < 4 else "2026-07-10" if i < 7 else "2026-08-10"
        email = f"person{i}@acme-co.com" if i < 7 else f"qa{i}@verify.test"
        s.append(f"INSERT INTO workspaces (id,name,owner_id) VALUES ('{uid('ws', i)}','w{i}','{uid('u', i)}');")
        s.append(f"INSERT INTO users (id,email,workspace_id,email_verified,created_at) VALUES "
                 f"('{uid('u', i)}','{email}','{uid('ws', i)}',{'true' if i < 3 else 'false'},'{month}');")

    def prompts(user: int, week_offset: int, n: int, ts_expr: str | None = None):
        thread = uid("thread", user * 100 + week_offset)
        for k in range(n):
            ts = ts_expr or f"({base}) + interval '{week_offset} weeks' + interval '{k} hours'"
            for role in ("user", "assistant"):  # every prompt has a reply that must NOT be counted
                s.append("INSERT INTO copilot_messages (workspace_id,user_id,role,content,created_at,thread_id) VALUES "
                         f"('{uid('ws', user)}','{uid('u', user)}','{role}','x',{ts},'{thread}');")
    for w in range(3):
        prompts(0, w, 4)                        # u0: 12 prompts across 3 weeks
    prompts(1, 5, 6)                            # u1: 6 prompts, 1 week
    prompts(2, 6, 3)
    prompts(2, 7, 2)                            # u2: exactly 5 prompts across 2 weeks
    prompts(3, 0, 1, ts_expr="now() - interval '3 days'")   # u3: 1 prompt, recent
    for user, n in ((0, 3), (1, 7)):            # memory: u0 has 3 entries, u1 has 7
        entries = ",".join(f'{{"text":"fact {j}","source":"user_stated","created_at":"2026-01-01T00:00:00+00:00"}}'
                           for j in range(n))
        s.append(f"INSERT INTO agent_memory (workspace_id,user_id,content) VALUES "
                 f"('{uid('ws', user)}','{uid('u', user)}','[{entries}]'::jsonb);")
    for j in range(6):                          # tasks: 5 todo, 1 done
        s.append(f"INSERT INTO tasks (workspace_id,user_id,title,status) VALUES "
                 f"('{uid('ws', 0)}','{uid('u', 0)}','t{j}','{'completed' if j == 5 else 'todo'}');")
    s.append("INSERT INTO plans (id,name,price_monthly,price_yearly,limits) VALUES "
             "('spark','Spark',0,0,'{}'),('pro','Pro',1600,14400,'{}') ON CONFLICT (id) DO NOTHING;")
    for i, (plan, stripe) in enumerate([("spark", None), ("spark", None), ("spark", None),
                                        ("pro", "sub_real"), ("pro", None)]):   # a real pro and a comp pro
        sid = f"'{stripe}'" if stripe else "NULL"
        s.append("INSERT INTO subscriptions (workspace_id,plan_id,status,billing_cycle,stripe_subscription_id) VALUES "
                 f"('{uid('ws', i)}','{plan}','active','monthly',{sid});")
    for k in range(1, 11):                      # model log: 100..1000 ms (p50=550, p95=955), plus one 5000 ms call
        # No workspace_id: production's table has that column (a legacy shape that migration 021's
        # CREATE TABLE IF NOT EXISTS never reproduced on a fresh build) and the code never writes it.
        s.append("INSERT INTO model_usage_log (model,query_type,output_tokens,cost_usd,latency_ms,created_at) "
                 f"VALUES ('m1','FACTUAL',50,0.01,{k * 100},now() - interval '40 days');")
    s.append("INSERT INTO model_usage_log (model,query_type,output_tokens,cost_usd,latency_ms,created_at) "
             "VALUES ('m2','STRATEGIC',50,0.5,5000,now() - interval '40 days');")
    # The daily brief and its events. u0..u2 and u3 are ordinary accounts, u7 is QA-style.
    runs = [("b0a", 0, "now()::date", "llm", 1200), ("b0b", 0, "now()::date - 1", "deterministic", 300),
            ("b1", 1, "now()::date", "deterministic", 300), ("b2", 2, "now()::date", "deterministic", 300),
            ("b7", 7, "now()::date", "deterministic", 300)]
    for key, user, day, source, ms in runs:
        s.append("INSERT INTO brief_runs (id,workspace_id,user_id,brief_date,source,payload,generation_ms) VALUES "
                 f"('{uid(key)}','{uid('ws', user)}','{uid('u', user)}',{day},'{source}','{{}}'::jsonb,{ms});")
    events = [("b0a", 0, "viewed", 2), ("b0a", 0, "task_created", 1),     # u0 viewed AND acted
              ("b0b", 0, "viewed", 30),                                     # u0 yesterday's brief
              ("b1", 1, "viewed", 3),                                       # u1 viewed only
              ("b2", 2, "item_opened", 2),                                  # u2 acted WITHOUT viewing: must not count
              ("b7", 7, "viewed", 3), ("b7", 7, "task_created", 2)]         # u7 (QA-style) viewed and acted
    for key, user, et, hours in events:
        s.append("INSERT INTO brief_events (brief_id,workspace_id,user_id,event_type,created_at) VALUES "
                 f"('{uid(key)}','{uid('ws', user)}','{uid('u', user)}','{et}',now() - interval '{hours} hours');")
    return "\n".join(s)


def main() -> int:
    subprocess.run(["docker", "rm", "-f", C], capture_output=True)
    subprocess.run(["docker", "run", "-d", "--rm", "--name", C, "-e", "POSTGRES_PASSWORD=x", "-e", f"POSTGRES_DB={DB}",
                    "pgvector/pgvector:pg16"], check=True, capture_output=True)
    try:
        for _ in range(60):
            if subprocess.run(["docker", "exec", C, "pg_isready", "-U", U, "-d", DB], capture_output=True).returncode == 0:
                break
            time.sleep(1)
        time.sleep(2)
        order = [ln.strip() for ln in open(os.path.join(MIGRATIONS, "order.txt"), encoding="utf-8")
                 if ln.strip() and not ln.lstrip().startswith("#")]
        for f in order:
            psql("", stdin=open(os.path.join(MIGRATIONS, f), encoding="utf-8").read())
        baseline = psql("SELECT count(*) FROM users").strip()
        check("migrations really do seed one default user (the pulse must exclude it)", baseline, "1")
        psql("", stdin=seed_sql())
        today = psql("SELECT now()::date").strip()

        P, errors = pp.collect(pp.Db(C, U, DB))
        check("no query errors", errors, [])
        a, o = P["scopes"]["all"], P["scopes"]["organic"]
        check("accounts exclude the seed user (11 rows in users)", a["users"], 10)
        check("account classes: seed 1, test-like 3, other 7", P["accounts"], {"seed": 1, "test_like": 3, "other": 7})
        check("verified (all)", a["verified"], 3)
        check("signups by month (seed excluded)", P["signups_by_month"], {"2026-04": 4, "2026-07": 3, "2026-08": 3})
        check("last signup (seed, created today, excluded)", a["last_signup"], "2026-08-10")
        check("days since last signup uses the database clock", a["days_since_last_signup"],
              (datetime.date.fromisoformat(today) - datetime.date(2026, 8, 10)).days)
        check("prompts ignore assistant rows (24 user, 24 assistant seeded)", a["prompts"], 24)
        check("prompted users", a["prompted"], 4)
        check("engaged (>=5): u0, u1, and u2 at exactly 5", a["engaged"], 3)
        check("heavy (>=20)", a["heavy_20plus"], 0)
        check("returned (2+ distinct weeks): u0 and u2", a["returned"], 2)
        check("top user prompts / share", (a["top_user_prompts"], a["top_user_share"]), (12, 0.5))
        check("threads (u0:3, u1:1, u2:2, u3:1)", a["threads"], 7)
        check("last prompt is 3 days ago", P["last_prompt"]["days_ago"], 3)
        check("prompts by month sum to 24", sum(v["prompts"] for v in P["prompts_by_month"].values()), 24)
        check("active users in last 8 weeks (only u3)", sum(P["active_users_last_8_weeks"].values()), 1)
        check("memory users / max / avg", (a["users_with_memory"], a["memory_max_entries"], a["memory_avg_entries"]),
              (2, 7, 5))
        check("tasks by status (the product's done-state is 'completed')", P["tasks_by_status"],
              {"todo": 5, "completed": 1})
        check("connected workspaces", a["connected"], 0)
        check("paying counts the Stripe-backed pro only", a["paying"], 1)
        check("MRR is $16.00 (the comp pro row and the seed's spark add nothing)", P["revenue"]["mrr_usd"], 16.0)
        check("plan breakdown excludes the seed workspace's spark", P["revenue"]["by_plan"],
              {"spark": {"active": 3, "with_stripe_id": 0}, "pro": {"active": 2, "with_stripe_id": 1}})
        check("ORGANIC funnel drops exactly the 3 QA-style accounts (they had no prompts)", pp.funnel(P, "organic"),
              [("signed up", 7), ("verified email", 3), ("prompted (>=1)", 4), ("engaged (>=5 prompts)", 3),
               ("returned (2+ weeks)", 2), ("has memory", 2), ("connected a tool", 0), ("paying (stripe)", 1)])
        check("ALL funnel", pp.funnel(P, "all"),
              [("signed up", 10), ("verified email", 3), ("prompted (>=1)", 4), ("engaged (>=5 prompts)", 3),
               ("returned (2+ weeks)", 2), ("has memory", 2), ("connected a tool", 0), ("paying (stripe)", 1)])
        m = {x["model"]: x for x in P["model_calls"]}
        check("m1 n / p50 / p95", (m["m1"]["n"], m["m1"]["p50_ms"], m["m1"]["p95_ms"]), (10, 550, 955))
        check("m2 n / p50", (m["m2"]["n"], m["m2"]["p50_ms"]), (1, 5000))
        check("total model cost", P["model_log"]["total_cost_usd"], 0.6)
        check("model log is 37 days behind chat", P["model_log"]["days_behind_chat"], 37)
        fl = " | ".join(pp.findings(P))
        check("flags: no signups", "No signups in" in fl, True)
        check("flags: 3 of 10 look synthetic", "3 of 10 accounts look test/synthetic" in fl, True)
        check("flags: only 3/10 verified", "Only 3/10 signups verified" in fl, True)
        check("flags: no tool connected", "No tool has ever been connected" in fl, True)
        check("flags: model log stale", "model_usage_log is 37 days behind" in fl, True)
        check("does NOT flag a paying customer as missing", "No paying customer" in fl, False)
        check("does NOT flag recent prompts as stale", "No user prompt in" in fl, False)
        check("does NOT flag single-user at exactly 50%", "single-user usage" in fl, False)
        check("does NOT flag tasks at 6 total", "task board is not being used" in fl, False)
        # The finding's logic, on the product's real vocabulary (this exact mistake shipped once:
        # the check looked for 'done' while the product writes 'completed').
        busy_no_progress = "task board is not being used" in " | ".join(pp.findings(dict(P, tasks_by_status={"todo": 30})))
        busy_with_progress = "task board is not being used" in " | ".join(
            pp.findings(dict(P, tasks_by_status={"todo": 30, "completed": 5})))
        busy_with_legacy_done = "task board is not being used" in " | ".join(
            pp.findings(dict(P, tasks_by_status={"todo": 30, "done": 5})))
        check("flags 30 tasks with none completed", busy_no_progress, True)
        check("does NOT flag 30 tasks when 5 are 'completed'", busy_with_progress, False)
        check("does NOT flag 30 tasks when 5 are legacy 'done'", busy_with_legacy_done, False)
        # ── the daily brief and the north-star metric ───────────────────────────
        bf = P["brief"]
        check("brief is reported as deployed", bf["deployed"], True)
        check("ALL accounts: briefs / briefed users / viewed 7d / acted 7d",
              (bf["all"]["generated"], bf["all"]["briefed_users"], bf["all"]["viewed_7d"], bf["all"]["acted_7d"]), (5, 4, 3, 2))
        check("ORGANIC drops the QA-style account entirely",
              (bf["organic"]["generated"], bf["organic"]["briefed_users"], bf["organic"]["viewed_7d"], bf["organic"]["acted_7d"]),
              (4, 3, 2, 1))
        check("opening an item WITHOUT viewing the brief is not 'acted' (u2)", bf["all"]["acted_7d"], 2)
        check("generation mix: 1 llm @1200ms, 4 deterministic @300ms", bf["sources"],
              {"llm": {"n": 1, "avg_ms": 1200}, "deterministic": {"n": 4, "avg_ms": 300}})
        check("weekly series is non-empty and acted never exceeds viewed",
              bool(bf["weekly"]) and all(v["acted"] <= v["viewed"] for v in bf["weekly"].values()), True)
        fl2 = " | ".join(pp.findings(P))
        check("does NOT say the brief is undeployed or unviewed", ("not deployed" in fl2) or ("No one viewed" in fl2), False)
        # A database that predates migration 023, which is production today, must be reported, not errored.
        psql("DROP TABLE brief_events, brief_runs, brief_sources CASCADE")
        P2, errors2 = pp.collect(pp.Db(C, U, DB))
        check("a database without the brief tables is 'not deployed', with no query errors", (P2["brief"], errors2),
              ({"deployed": False}, []))
        check("and the finding says so", "not deployed to this database" in " | ".join(pp.findings(P2)), True)
        check("the report still renders without the brief tables", "not deployed to this database" in pp.render(P2, errors2), True)
    finally:
        subprocess.run(["docker", "rm", "-f", C], capture_output=True)
    print()
    print("FAILED: " + ", ".join(_fail) if _fail else "ALL CHECKS PASSED: the pulse reports the known answer exactly.")
    return 1 if _fail else 0


if __name__ == "__main__":
    sys.exit(main())
