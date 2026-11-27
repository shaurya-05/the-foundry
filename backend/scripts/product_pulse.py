"""Product pulse: the few numbers that say whether anyone is using FOUND3RY.

Read-only. Aggregates only: counts, dates, percentiles. No emails, no message
content, no names ever leave the database.

Why this exists: engineering throughput here is high and sustained, but nothing
measured whether it was converting into use. The first hand-run of this found three
errors in its own author's numbers: assistant replies had been counted as user
messages, the migration-seeded dev account was counted as a signup, and many of the
"users" looked like QA accounts. A metric that can be wrong that quietly needs a
calibrated instrument; scripts/verify_product_pulse.py checks this one against a
known answer.

Definitions (the unit is a USER prompt, role='user', never an assistant reply):
  seed         the dev account migration 001 inserts. Never a user; excluded everywhere.
  test-like    HEURISTIC: email/name patterns typical of QA accounts (see TEST_LIKE). It
               can be wrong in both directions; it exists so the funnel can be shown with
               and without them, not to name anyone.
  prompted     sent >= 1 prompt        engaged   sent >= 5 prompts
  returned     prompted in >= 2 distinct calendar weeks
  connected    workspace has >= 1 oauth connection (a real tool linked)
  paying       active subscription WITH a stripe_subscription_id (a plan row without one
               is a comp or a test, not revenue)

Usage:
    python scripts/product_pulse.py                         # prod container defaults
    python scripts/product_pulse.py --json
    python scripts/product_pulse.py --container foundry_postgres_prod --db-user foundry --db foundry_db

Runs `psql` inside the container, so no database password is needed or handled, and the
session is forced read-only. Exit code: 0 ok, 2 if any query failed (a partial report is
never presented as whole).
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

SEP = chr(9)
DONE_STATES = ("completed", "done")
SEED ="00000000-0000-0000-0000-000000000001"   # migrations/001_initial.sql: default dev user AND workspace
TEST_LIKE = (r"u.email ~* '\.(test|invalid|local|example)$' "
             r"OR u.email ~* '@(example|test|verify|foundry)\.' "
             r"OR u.email ~* '(^|[._+-])(test|qa|demo|dev|probe|prompt|e2e)([._+@0-9-]|$)' "
             r"OR coalesce(u.display_name,'') ~* '(test|demo|probe|e2e)'")


class Db:
    def __init__(self, container: str, user: str, name: str):
        self.container, self.user, self.name = container, user, name

    def rows(self, sql: str) -> list[list[str]]:
        # PGOPTIONS makes the session read-only: this script cannot write even if edited to.
        p = subprocess.run(
            ["docker", "exec", "-e", "PGOPTIONS=-c default_transaction_read_only=on", self.container,
             "psql", "-U", self.user, "-d", self.name, "-tA", "-F", SEP, "-c", sql],
            capture_output=True, timeout=90)
        if p.returncode != 0:
            tail = (p.stderr.decode("utf-8", "replace").strip().splitlines() or ["psql failed"])[-1]
            raise RuntimeError(tail)
        return [ln.split(SEP) for ln in p.stdout.decode("utf-8", "replace").splitlines() if ln.strip()]

    def one(self, sql: str) -> list[str]:
        r = self.rows(sql)
        return r[0] if r else []


def num(x, default=0):
    try:
        return int(x)
    except (TypeError, ValueError):
        try:
            return float(x)
        except (TypeError, ValueError):
            return default


def scope_cte(organic: bool) -> str:
    """`organic` also drops test-like accounts. The seed account is always dropped."""
    cond = f"u.deleted_at IS NULL AND u.id <> '{SEED}'" + (f" AND NOT ({TEST_LIKE})" if organic else "")
    return f"scope AS (SELECT u.id, u.workspace_id, u.email_verified, u.created_at FROM users u WHERE {cond})"


def collect(db: Db) -> tuple[dict, list[str]]:
    errors: list[str] = []

    def safe(label, fn, default=None):
        try:
            return fn()
        except Exception as e:  # reported, never swallowed
            errors.append(f"{label}: {e}")
            return default

    P: dict = {"scopes": {}}

    for name, organic in (("all", False), ("organic", True)):
        cte = scope_cte(organic)
        u = safe(f"{name}.users", lambda: db.one(
            f"WITH {cte} SELECT count(*), count(*) FILTER (WHERE email_verified), min(created_at)::date, "
            "max(created_at)::date, (now()::date - max(created_at)::date) FROM scope"), [])
        e = safe(f"{name}.engagement", lambda: db.one(
            f"WITH {cte}, p AS (SELECT m.user_id, count(*) n, count(DISTINCT date_trunc('week', m.created_at)) wk, "
            "count(DISTINCT m.thread_id) th FROM copilot_messages m JOIN scope s ON s.id=m.user_id "
            "WHERE m.role='user' GROUP BY 1) "
            "SELECT coalesce(sum(n),0), count(*), count(*) FILTER (WHERE n>=5), count(*) FILTER (WHERE n>=20), "
            "count(*) FILTER (WHERE wk>=2), coalesce(max(n),0), coalesce(sum(th),0) FROM p"), [])
        mem = safe(f"{name}.memory", lambda: db.one(
            f"WITH {cte} SELECT count(*), coalesce(max(jsonb_array_length(a.content)),0), "
            "coalesce(round(avg(jsonb_array_length(a.content))),0) FROM agent_memory a JOIN scope s ON s.id=a.user_id"), [])
        conn = safe(f"{name}.connected", lambda: num(db.one(
            f"WITH {cte} SELECT count(DISTINCT o.workspace_id) FROM oauth_connections o "
            "JOIN scope s ON s.workspace_id=o.workspace_id")[0]), None)
        paying = safe(f"{name}.paying", lambda: num(db.one(
            f"WITH {cte} SELECT count(*) FROM subscriptions b JOIN scope s ON s.workspace_id=b.workspace_id "
            "WHERE b.status='active' AND b.stripe_subscription_id IS NOT NULL")[0]), None)
        prompts = num(e[0]) if e else None
        top = num(e[5]) if e else None
        P["scopes"][name] = {
            "users": num(u[0]) if u else None, "verified": num(u[1]) if u else None,
            "first_signup": u[2] if u else None, "last_signup": u[3] if u else None,
            "days_since_last_signup": num(u[4], None) if u and len(u) > 4 and u[4] else None,
            "prompts": prompts, "prompted": num(e[1]) if e else None, "engaged": num(e[2]) if e else None,
            "heavy_20plus": num(e[3]) if e else None, "returned": num(e[4]) if e else None,
            "top_user_prompts": top, "top_user_share": round(top / prompts, 3) if prompts else None,
            "threads": num(e[6]) if e else None,
            "users_with_memory": num(mem[0]) if mem else None, "memory_max_entries": num(mem[1]) if mem else None,
            "memory_avg_entries": num(mem[2]) if mem else None,
            "connected": conn, "paying": paying}

    cls = safe("accounts", lambda: db.one(
        f"SELECT count(*) FILTER (WHERE u.id = '{SEED}'), "
        f"count(*) FILTER (WHERE u.id <> '{SEED}' AND ({TEST_LIKE})), "
        f"count(*) FILTER (WHERE u.id <> '{SEED}' AND NOT ({TEST_LIKE})) FROM users u WHERE u.deleted_at IS NULL"), [])
    P["accounts"] = {"seed": num(cls[0]) if cls else None, "test_like": num(cls[1]) if cls else None,
                     "other": num(cls[2]) if cls else None}

    P["signups_by_month"] = safe("signups_by_month", lambda: {
        r[0]: num(r[1]) for r in db.rows(
            f"WITH {scope_cte(False)} SELECT to_char(date_trunc('month', created_at),'YYYY-MM'), count(*) "
            "FROM scope GROUP BY 1 ORDER BY 1")}, {})
    P["prompts_by_month"] = safe("prompts_by_month", lambda: {
        r[0]: {"prompts": num(r[1]), "users": num(r[2])} for r in db.rows(
            f"WITH {scope_cte(False)} SELECT to_char(date_trunc('month', m.created_at),'YYYY-MM'), count(*), "
            "count(DISTINCT m.user_id) FROM copilot_messages m JOIN scope s ON s.id=m.user_id "
            "WHERE m.role='user' GROUP BY 1 ORDER BY 1")}, {})
    P["active_users_last_8_weeks"] = safe("wau", lambda: {
        r[0]: num(r[1]) for r in db.rows(
            f"WITH {scope_cte(False)} SELECT date_trunc('week', m.created_at)::date, count(DISTINCT m.user_id) "
            "FROM copilot_messages m JOIN scope s ON s.id=m.user_id "
            "WHERE m.role='user' AND m.created_at > now() - interval '8 weeks' GROUP BY 1 ORDER BY 1")}, {})
    last = safe("last_prompt", lambda: db.one(
        f"WITH {scope_cte(False)} SELECT max(m.created_at)::date, (now()::date - max(m.created_at)::date) "
        "FROM copilot_messages m JOIN scope s ON s.id=m.user_id WHERE m.role='user'"), [])
    P["last_prompt"] = {"date": last[0] if last and last[0] else None,
                        "days_ago": num(last[1], None) if last and len(last) > 1 and last[1] else None}

    def count_of(table):
        return safe(f"count({table})", lambda: num(db.one(f"SELECT count(*) FROM {table}")[0]), None)
    P["depth"] = {t: count_of(t) for t in (
        "projects", "ventures", "agent_runs", "pipeline_runs", "knowledge_items", "watches",
        "oauth_connections", "docs", "events", "graph_tasks", "edges")}
    P["tasks_by_status"] = safe("tasks", lambda: {r[0]: num(r[1]) for r in db.rows(
        "SELECT coalesce(status,'null'), count(*) FROM tasks GROUP BY 1 ORDER BY 2 DESC")}, {})

    subs = safe("subscriptions", lambda: db.rows(
        "SELECT s.plan_id, count(*), count(s.stripe_subscription_id), coalesce(max(p.price_monthly),0), "
        "coalesce(max(p.price_yearly),0), count(*) FILTER (WHERE s.stripe_subscription_id IS NOT NULL "
        "AND s.billing_cycle='yearly') FROM subscriptions s LEFT JOIN plans p ON p.id=s.plan_id "
        f"WHERE s.status='active' AND s.workspace_id <> '{SEED}' GROUP BY s.plan_id"), [])
    mrr_cents, paying_all, by_plan = 0.0, 0, {}
    for plan, n, with_stripe, pm, py, yearly_with_stripe in subs:
        n, w, pm, py, yw = num(n), num(with_stripe), num(pm), num(py), num(yearly_with_stripe)
        by_plan[plan] = {"active": n, "with_stripe_id": w}
        paying_all += w
        mrr_cents += (w - yw) * pm + yw * (py / 12.0)
    P["revenue"] = {"by_plan": by_plan, "paying": paying_all, "mrr_usd": round(mrr_cents / 100.0, 2)}

    # The daily brief and the north-star metric. A database that predates migration 023 does not have
    # the tables; that is a fact to report ("not deployed"), not a query failure to hide in `errors`.
    deployed = safe("brief.deployed", lambda: db.one("SELECT to_regclass('public.brief_runs') IS NOT NULL")[0] == "t", False)
    P["brief"] = {"deployed": bool(deployed)}
    if deployed:
        for name, organic in (("all", False), ("organic", True)):
            cte = scope_cte(organic)
            runs = safe(f"brief.{name}.runs", lambda: db.one(
                f"WITH {cte} SELECT count(*), count(DISTINCT r.user_id) FROM brief_runs r JOIN scope s ON s.id=r.user_id"), [])
            wk = safe(f"brief.{name}.week", lambda: db.one(
                f"WITH {cte}, w AS (SELECT e.user_id, bool_or(e.event_type='viewed') v, "
                "bool_or(e.event_type IN ('task_created','item_opened')) a FROM brief_events e "
                "JOIN scope s ON s.id=e.user_id WHERE e.created_at > now() - interval '7 days' GROUP BY e.user_id) "
                "SELECT count(*) FILTER (WHERE v), count(*) FILTER (WHERE v AND a) FROM w"), [])
            P["brief"][name] = {"generated": num(runs[0]) if runs else None, "briefed_users": num(runs[1]) if runs else None,
                                "viewed_7d": num(wk[0]) if wk else None, "acted_7d": num(wk[1]) if wk else None}
        P["brief"]["weekly"] = safe("brief.weekly", lambda: {
            r[0]: {"viewed": num(r[1]), "acted": num(r[2])} for r in db.rows(
                f"WITH {scope_cte(False)}, w AS (SELECT date_trunc('week', e.created_at)::date wk, e.user_id, "
                "bool_or(e.event_type='viewed') v, bool_or(e.event_type IN ('task_created','item_opened')) a "
                "FROM brief_events e JOIN scope s ON s.id=e.user_id GROUP BY 1, 2) "
                "SELECT wk, count(*) FILTER (WHERE v), count(*) FILTER (WHERE v AND a) FROM w GROUP BY wk "
                "ORDER BY wk DESC LIMIT 8")}, {})
        P["brief"]["sources"] = safe("brief.sources", lambda: {
            r[0]: {"n": num(r[1]), "avg_ms": num(r[2])} for r in db.rows(
                f"WITH {scope_cte(False)} SELECT r.source, count(*), coalesce(round(avg(r.generation_ms)),0) "
                "FROM brief_runs r JOIN scope s ON s.id=r.user_id GROUP BY 1")}, {})

    models = safe("models", lambda: db.rows(
        "SELECT coalesce(query_type,'?'), model, count(*), round(percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms)), "
        "round(percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms)), round(avg(output_tokens)), "
        "round(sum(cost_usd)::numeric,4) FROM model_usage_log GROUP BY 1,2 ORDER BY 3 DESC"), [])
    P["model_calls"] = [{"tier": r[0], "model": r[1], "n": num(r[2]), "p50_ms": num(r[3]), "p95_ms": num(r[4]),
                         "avg_out_tokens": num(r[5]), "cost_usd": num(r[6])} for r in models]
    ml = safe("model_log_range", lambda: db.one(
        "SELECT min(created_at)::date, max(created_at)::date, round(sum(cost_usd)::numeric,4), count(*) FROM model_usage_log"), [])
    P["model_log"] = {"first": ml[0] if ml and ml[0] else None, "last": ml[1] if ml and ml[1] else None,
                      "total_cost_usd": num(ml[2]) if ml and ml[2] else 0, "calls": num(ml[3]) if ml else 0}
    gap = safe("log_gap", lambda: db.one(
        "SELECT (SELECT max(created_at)::date FROM copilot_messages WHERE role='user') - "
        "(SELECT max(created_at)::date FROM model_usage_log)"), [])
    P["model_log"]["days_behind_chat"] = num(gap[0], None) if gap and gap[0] else None
    return P, errors


def funnel(P: dict, scope: str = "all") -> list[tuple[str, int | None]]:
    s = P["scopes"][scope]
    return [("signed up", s["users"]), ("verified email", s["verified"]), ("prompted (>=1)", s["prompted"]),
            ("engaged (>=5 prompts)", s["engaged"]), ("returned (2+ weeks)", s["returned"]),
            ("has memory", s["users_with_memory"]), ("connected a tool", s["connected"]),
            ("paying (stripe)", s["paying"])]


def findings(P: dict) -> list[str]:
    f: list[str] = []
    a, o = P["scopes"]["all"], P["scopes"]["organic"]
    acc = P["accounts"]
    if a["days_since_last_signup"] is not None and a["days_since_last_signup"] > 30:
        f.append(f"No signups in {a['days_since_last_signup']} days.")
    la = P["last_prompt"]["days_ago"]
    if la is not None and la > 14:
        f.append(f"No user prompt in {la} days (last {P['last_prompt']['date']}).")
    total_acc = (acc["test_like"] or 0) + (acc["other"] or 0)
    if total_acc and (acc["test_like"] or 0) / total_acc >= 0.25:
        f.append(f"{acc['test_like']} of {total_acc} accounts look test/synthetic (heuristic): "
                 f"organic funnel is {o['users']} accounts, {o['prompted']} prompted, {o['engaged']} engaged.")
    if a["users"] and a["verified"] is not None and a["verified"] / a["users"] < 0.5:
        f.append(f"Only {a['verified']}/{a['users']} signups verified their email (is outbound email configured?).")
    if a["connected"] == 0:
        f.append("No tool has ever been connected: the cross-tool promise has never run on real data.")
    if P["revenue"]["paying"] == 0:
        f.append("No paying customer (no active subscription carries a Stripe id).")
    # The product's own done-state is 'completed' (TasksClient); 'done' is accepted too.
    # Checking only 'done' would fire this finding falsely once real work is completed.
    done = sum(P["tasks_by_status"].get(k, 0) for k in DONE_STATES)
    total_tasks = sum(P["tasks_by_status"].values())
    if total_tasks >= 20 and done == 0:
        f.append(f"{total_tasks} tasks exist and none is done: the task board is not being used to finish work.")
    if a["top_user_share"] is not None and a["top_user_share"] > 0.5 and (a["engaged"] or 0) < 5:
        f.append(f"One user sent {round(a['top_user_share'] * 100)}% of all prompts and only {a['engaged']} users sent 5+: "
                 "this is single-user usage, not a product signal yet.")
    gap = P["model_log"]["days_behind_chat"]
    if gap is not None and gap > 7:
        f.append(f"model_usage_log is {gap} days behind chat activity: cost and latency of the main path are unobserved.")
    b = P.get("brief") or {}
    if not b.get("deployed"):
        f.append("The daily brief is not deployed to this database (migration 023 is missing): "
                 "the north-star metric cannot be computed here yet.")
    elif b["all"]["generated"] == 0:
        f.append("The daily brief is deployed but no one has been briefed yet.")
    elif b["all"]["viewed_7d"] == 0:
        f.append("No one viewed a brief in the last 7 days.")
    return f


def render(P: dict, errors: list[str]) -> str:
    a = P["scopes"]["all"]
    out = ["PRODUCT PULSE  (read-only; unit = user prompt, role='user'; seed account excluded)", ""]
    out.append(f"Accounts {a['users']}  first signup {a['first_signup']}  last signup {a['last_signup']}  "
               f"({a['days_since_last_signup']} days ago)")
    out.append(f"  classes (heuristic): seed={P['accounts']['seed']} test-like={P['accounts']['test_like']} "
               f"other={P['accounts']['other']}")
    out.append("Signups by month: " + (", ".join(f"{k}={v}" for k, v in P["signups_by_month"].items()) or "none"))
    out.append(f"Prompts {a['prompts']} in {a['threads']} threads; last {P['last_prompt']['date']} "
               f"({P['last_prompt']['days_ago']} days ago); top user = {a['top_user_prompts']} "
               f"({round((a['top_user_share'] or 0) * 100)}%)")
    out.append("Prompts by month: " + (", ".join(f"{k}={v['prompts']}/{v['users']}u" for k, v in P["prompts_by_month"].items()) or "none"))
    out.append("Active users per week (last 8): " + (", ".join(f"{k}={v}" for k, v in P["active_users_last_8_weeks"].items()) or "none"))
    out += ["", f"FUNNEL                       {'all accounts':>14}   {'excl. test-like':>16}"]
    fa, fo = funnel(P, "all"), funnel(P, "organic")
    ba, bo = a["users"] or 0, P["scopes"]["organic"]["users"] or 0

    def cell(n, base):
        return f"{(n if n is not None else 'n/a'):>5} {('%3d%%' % round(100 * n / base)) if (base and n is not None) else '  n/a'}"
    for (label, na), (_, no) in zip(fa, fo):
        out.append(f"  {label:<26}{cell(na, ba):>14}   {cell(no, bo):>16}")
    d = P["depth"]
    out += ["", "DEPTH: " + ", ".join(f"{k}={v}" for k, v in d.items()),
            f"Tasks by status: {P['tasks_by_status']}",
            f"Memory (all): {a['users_with_memory']} users, max {a['memory_max_entries']} entries, avg {a['memory_avg_entries']}",
            f"Revenue: paying={P['revenue']['paying']}  MRR=${P['revenue']['mrr_usd']}  plans={P['revenue']['by_plan']}",
            "", f"MODEL CALLS (log {P['model_log']['first']} .. {P['model_log']['last']}, "
            f"{P['model_log']['calls']} calls, ${P['model_log']['total_cost_usd']} total)"]
    out.append(f"  {'tier':<10}{'model':<28}{'n':>5}{'p50 ms':>8}{'p95 ms':>8}{'out tok':>8}{'cost $':>9}")
    for m in P["model_calls"]:
        out.append(f"  {m['tier']:<10}{m['model']:<28}{m['n']:>5}{m['p50_ms']:>8}{m['p95_ms']:>8}{m['avg_out_tokens']:>8}{m['cost_usd']:>9}")
    b = P["brief"]
    out += ["", "DAILY BRIEF (north star: weekly briefed operators who act on it)"]
    if not b["deployed"]:
        out.append("  not deployed to this database")
    else:
        for name, label in (("all", "all accounts"), ("organic", "excl. test-like")):
            s = b[name]
            out.append(f"  {label:<16} briefs={s['generated']}  briefed users={s['briefed_users']}  "
                       f"viewed (7d)={s['viewed_7d']}  ACTED (7d)={s['acted_7d']}")
        out.append("  by week (viewed/acted): " + (", ".join(f"{k}={v['viewed']}/{v['acted']}" for k, v in b["weekly"].items()) or "none"))
        out.append("  generation: " + (", ".join(f"{k} n={v['n']} avg {v['avg_ms']}ms" for k, v in b["sources"].items()) or "none"))
    fs = findings(P)
    out += ["", "FINDINGS" + ("" if fs else ": none")] + [f"  - {x}" for x in fs]
    if errors:
        out += ["", "QUERY ERRORS (report is INCOMPLETE):"] + [f"  ! {x}" for x in errors]
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--container", default=os.getenv("PULSE_CONTAINER", "foundry_postgres_prod"))
    ap.add_argument("--db-user", default=os.getenv("PULSE_DB_USER", "foundry"))
    ap.add_argument("--db", default=os.getenv("PULSE_DB", "foundry_db"))
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    P, errors = collect(Db(a.container, a.db_user, a.db))
    P["funnel_all"] = dict(funnel(P, "all"))
    P["funnel_organic"] = dict(funnel(P, "organic"))
    P["findings"] = findings(P)
    if a.json:
        print(json.dumps({"pulse": P, "errors": errors}, indent=1, default=str))
    else:
        print(render(P, errors))
    return 2 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
