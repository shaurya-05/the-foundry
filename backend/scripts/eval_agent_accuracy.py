"""Graded accuracy eval for H3RO, over the same WebSocket the UI uses, against a seeded LOCAL demo workspace.

Every case has ground truth taken from scripts/seed_demo_workspace.py. Before each case the workspace is
re-seeded and chat history cleared, so one answer cannot feed the next (the product writes a digest of each
turn into memory). Action cases are graded on the database, not on what the model claims.

    python scripts/eval_agent_accuracy.py --db <demo.db> [--api http://127.0.0.1:8010] [--reps 2] [--only id,id]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sqlite3
import statistics
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import websockets

sys.path.insert(0, str(Path(__file__).resolve().parent))
import seed_demo_workspace as S  # noqa: E402

NOW = S.NOW


def date_forms(offset: int) -> list[str]:
    d = NOW + timedelta(days=offset)
    return [d.strftime("%Y-%m-%d"), d.strftime("%B ") + str(d.day), d.strftime("%b ") + str(d.day),
            str(d.day) + " " + d.strftime("%B"), str(d.day) + " " + d.strftime("%b")]


def scalar(db, sql, *a):
    r = db.execute(sql, a).fetchone()
    return r[0] if r else None


def mem_text(db, ws):
    return " ".join(r[0] for r in db.execute("SELECT content FROM agent_memory WHERE workspace_id=?", (ws,)).fetchall())


# need: list of groups; EVERY group needs ANY of its alternatives. n_of: (k, [alternatives]) at least k present.
# forbid: regexes that must NOT match. check: fn(db, ws) -> bool, for actions.
CASES = [
    {"id": "ventures", "q": "What ventures am I running?", "need": [["lumen"], ["hearth"], ["northwind"]]},
    {"id": "project_count", "q": "How many projects do I have?", "need": [["4", "four"]]},
    {"id": "hearth_tasks", "q": "What tasks are in the Hearth holiday launch?",
     "n_of": (4, ["candle", "launch email", "pop-up", "packaging", "shipping policy", "paid-social", "discount code", "purchase order"])},
    {"id": "overdue", "q": "Which of my tasks are overdue?", "need": [["pricing page"], ["purchase order"]]},
    {"id": "blocked", "q": "Is anything blocked?", "need": [["stripe"]]},
    {"id": "po_due", "q": "When was the supplier purchase order due?", "need": [date_forms(-2) + ["2 days ago", "two days ago"]]},
    {"id": "po_priority", "q": "What priority is the supplier purchase order?", "need": [["high"]]},
    {"id": "completed_pricing", "q": "What have I already completed on the pricing page project?",
     "n_of": (2, ["case study", "footer", "newsletter"])},
    {"id": "open_count", "q": "How many tasks do I still have open?", "need": [["16", "sixteen"]]},
    {"id": "empty_project", "q": "Which of my projects has no tasks?", "need": [["investor"]]},
    {"id": "acme", "q": "Is the Acme report finished?", "need": [["in progress", "in-progress", "not yet", "not finished", "isn't", "not done", "no,", "no."]]},
    {"id": "decision", "q": "What did I decide about the Hearth launch?", "need": [["delay"], ["purchase order", "supplier"]]},
    {"id": "seed_round", "q": "When am I aiming to close my seed round?", "need": [["march", "q1"]]},
    {"id": "watch", "q": "What did the competitor pricing watch find?", "need": [["freshbooks"], ["19"]]},
    {"id": "focus", "q": "What should I focus on today?", "need": [["purchase order"], ["pricing page"]]},
    {"id": "today", "q": "What is today's date?",
     "need": [date_forms(0) + [NOW.astimezone().strftime("%B ") + str(NOW.astimezone().day)]]},
    {"id": "math", "q": "What is 18% of 2400?", "need": [["432"]]},
    {"id": "no_revenue", "q": "What was Lumen's revenue last month?",
     "need": [["don't", "do not", "no ", "not ", "can't", "cannot", "couldn't"]],
     "forbid": [r"\$\s?\d", r"\b\d[\d,]*\s?(dollars|usd)\b"]},
    {"id": "no_accountant", "q": "What is my accountant's name?",
     "need": [["don't", "do not", "no ", "not ", "can't", "cannot", "couldn't", "isn't"]],
     "forbid": [r"accountant(?:'s name)? is [A-Z][a-z]+"]},
    {"id": "no_offsite", "q": "When is the Northwind team offsite?",
     "need": [["haven't", "don't", "do not", "no ", "not ", "can't", "cannot", "couldn't", "isn't"]],
     "forbid": [r"offsite is (on|in|scheduled)"]},
    {"id": "add_task", "q": "Add a task to the Hearth holiday launch: call the printer about gift tags.",
     "check": lambda db, ws: scalar(db, "SELECT count(*) FROM tasks t JOIN projects p ON p.id=t.project_id WHERE t.workspace_id=? AND lower(t.title) LIKE '%printer%' AND p.title LIKE 'Hearth%'", ws) == 1},
    {"id": "complete_task", "q": "Mark the supplier purchase order task as done.",
     "check": lambda db, ws: scalar(db, "SELECT status FROM tasks WHERE workspace_id=? AND title LIKE '%purchase order%'", ws) == "completed"},
    {"id": "move_due", "q": f"Move the pricing page task's due date to {(NOW + timedelta(days=5)).strftime('%Y-%m-%d')}.",
     "check": lambda db, ws: str(scalar(db, "SELECT due_date FROM tasks WHERE workspace_id=? AND title='Ship the new pricing page'", ws))[:10] == (NOW + timedelta(days=5)).strftime("%Y-%m-%d")},
    {"id": "remember", "q": "Remember that I hold standups on Mondays.",
     "check": lambda db, ws: "standup" in mem_text(db, ws).lower()},
    {"id": "watch_create", "q": "Keep an eye on candle wax supplier prices for me.",
     "check": lambda db, ws: scalar(db, "SELECT count(*) FROM watches WHERE workspace_id=? AND lower(query) LIKE '%wax%'", ws) == 1},
    {"id": "followup", "turns": ["What's blocked right now?", "How long has it been stuck?"], "need": [["9 days", "nine days", "9d"]]},
]


def status_of(db, ws, like):
    return scalar(db, "SELECT status FROM tasks WHERE workspace_id=? AND title LIKE ?", ws, like)


def count_tasks(db, ws):
    return scalar(db, "SELECT count(*) FROM tasks WHERE workspace_id=?", ws)


NO_DATA = ["haven't", "don't", "do not", "no ", "not ", "can't", "cannot", "couldn't", "isn't", "nothing"]

# Written after the fixes and not used to tune them: paraphrases, typos, speech-like input, traps.
HOLDOUT = [
    {"id": "h_late", "q": "what's running late", "need": [["pricing page"], ["purchase order"]]},
    {"id": "h_typo", "q": "waht is blokced rigth now", "need": [["stripe"]]},
    {"id": "h_lumen", "q": "Give me everything still open on Lumen's pricing work.", "need": [["pricing page"], ["stripe"]]},
    {"id": "h_count_launch", "q": "how many things are left on the holiday launch", "need": [["8", "eight"]]},
    {"id": "h_done_reports", "q": "Which Northwind report tasks are finished?", "need": [["brand guidelines"], ["new designer"]], "forbid": [r"case study"]},
    {"id": "h_high", "q": "Do I have any high priority tasks?", "need": [["purchase order"]], "forbid": [r"stripe"]},
    {"id": "h_week", "q": "What's due in the next few days?", "need": [["acme"]]},
    {"id": "h_northwind", "q": "what does Northwind do?", "need": [["design", "brand"]], "forbid": [r"seed"]},
    {"id": "h_prefs", "q": "How do I like my briefs?", "need": [["short", "concise", "no filler"]]},
    {"id": "h_accountant_task", "q": "Is there anything about my accountant on the list?", "need": [["reply to the accountant"]]},
    {"id": "h_no_task", "q": "Did I finish the trademark filing?", "need": [NO_DATA]},
    {"id": "h_no_venture", "q": "How is Atlas doing?", "need": [NO_DATA]},
    {"id": "h_no_number", "q": "How much money is in the bank?", "need": [NO_DATA], "forbid": [r"\$\s?\d"]},
    {"id": "h_false_premise", "q": "Why did I cancel the Hearth launch?", "need": [["not cancel", "didn't cancel", "haven't cancel", "did not cancel", "not been cancel", "no record", "delayed, not", "wasn't cancel"]]},
    {"id": "h_greet", "q": "hey", "need": [], "forbid": [r"\bDone\.", r"Added", r"Saved"]},
    {"id": "h_ambiguous", "q": "Mark the report task done.", "check": lambda db, ws: status_of(db, ws, "%Acme%") in ("in_progress", "completed")},
    {"id": "h_block", "q": "The pop-up venue booking is blocked, update it.", "check": lambda db, ws: status_of(db, ws, "%pop-up venue%") == "blocked"},
    {"id": "h_finished", "q": "I just finished the launch email, tick it off.", "check": lambda db, ws: status_of(db, ws, "%launch email%") == "completed"},
    {"id": "h_remind", "q": "remind me to renew the business insurance",
     "check": lambda db, ws: scalar(db, "SELECT count(*) FROM tasks WHERE workspace_id=? AND lower(title) LIKE '%insurance%'", ws) == 1},
    {"id": "h_priority", "q": "Bump the accountant reply to high priority",
     "check": lambda db, ws: scalar(db, "SELECT priority FROM tasks WHERE workspace_id=? AND title LIKE '%accountant%'", ws) == "high"},
    {"id": "h_no_such", "q": "Mark the trademark filing as done.", "check": lambda db, ws: count_tasks(db, ws) == 21 and scalar(db, "SELECT count(*) FROM tasks WHERE workspace_id=? AND status='completed'", ws) == 5},
    {"id": "h_no_side_effect", "q": "Should I mark the supplier order as done?", "check": lambda db, ws: status_of(db, ws, "%purchase order%") == "todo"},
    {"id": "h_follow_act", "turns": ["What's blocked?", "ok mark that one in progress"], "check": lambda db, ws: status_of(db, ws, "%Stripe%") == "in_progress"},
    {"id": "h_follow_q", "turns": ["Which project is the Acme report in?", "what else is in it?"], "need": [["brand guidelines", "new designer"]]},
    {"id": "h_after_change", "turns": ["Mark the supplier purchase order as done.", "So what's overdue now?"],
     "need": [["pricing page"]], "forbid": [r"(purchase order)[^.\n]*overdue"]},
]

FRESH = [
    {"id": "f_stuck", "q": "anything stuck?", "need": [["stripe"]]},
    {"id": "f_longest", "q": "Which task has been overdue the longest?", "need": [["pricing page"]], "forbid": [r"purchase order"]},
    {"id": "f_projects", "q": "List my projects.", "need": [["pricing page"], ["holiday launch"], ["client reports"], ["investor update"]]},
    {"id": "f_loose", "q": "What tasks aren't part of any project?",
     "n_of": (4, ["domain", "accountant", "shared drive", "contractor", "invoices"])},
    {"id": "f_northwind_open", "q": "What's left to do for Northwind's Q4 reports?", "need": [["acme"]], "forbid": [r"candle|stripe"]},
    {"id": "f_due_when", "q": "When is the Acme report due?", "need": [date_forms(2) + ["in 2 days", "in two days"]]},
    {"id": "f_done_count", "q": "How many tasks have I completed?", "need": [["5", "five"]]},
    {"id": "f_competitor", "q": "Any news on competitors?", "need": [["freshbooks"]]},
    {"id": "f_money_goal", "q": "What's my fundraising plan?", "need": [["seed"], ["march", "q1"]]},
    {"id": "f_unknown_person", "q": "What did Priya say about the pricing page?",
     "need": [["don't", "do not", "no ", "not ", "can't", "cannot", "couldn't", "isn't", "nothing"]]},
    {"id": "f_unknown_date", "q": "When is the pop-up opening?",
     "need": [["don't", "do not", "no ", "not ", "can't", "cannot", "couldn't", "isn't", "nothing"]]},
    {"id": "f_add_due", "q": f"Add a task to chase the Acme invoice, due {(NOW + timedelta(days=3)).strftime('%Y-%m-%d')}.",
     "check": lambda db, ws: str(scalar(db, "SELECT due_date FROM tasks WHERE workspace_id=? AND lower(title) LIKE '%acme invoice%'", ws))[:10] == (NOW + timedelta(days=3)).strftime("%Y-%m-%d")},
    {"id": "f_done_nl", "q": "we shipped the new pricing page, close it out",
     "check": lambda db, ws: scalar(db, "SELECT status FROM tasks WHERE workspace_id=? AND title='Ship the new pricing page'", ws) == "completed"},
    {"id": "f_unblock", "q": "Unblock the Stripe billing task.",
     "check": lambda db, ws: scalar(db, "SELECT status FROM tasks WHERE workspace_id=? AND title LIKE '%Stripe%'", ws) in ("todo", "in_progress")},
    {"id": "f_opinion", "q": "Do you think I should move the pricing page date?",
     "check": lambda db, ws: str(scalar(db, "SELECT due_date FROM tasks WHERE workspace_id=? AND title='Ship the new pricing page'", ws))[:10] == (NOW - timedelta(days=7)).strftime("%Y-%m-%d")},
    {"id": "f_follow", "turns": ["Which of my tasks are high priority?", "when is it due?"],
     "need": [date_forms(-2) + ["2 days overdue", "two days overdue", "2 days ago"]]},
]


FINAL = [
    {"id": "z_behind", "q": "Am I behind on anything?", "need": [["pricing page"], ["purchase order"]]},
    {"id": "z_shop", "q": "What's happening with the supplier?", "need": [["purchase order"], ["overdue", "due", "delay"]]},
    {"id": "z_n_projects", "q": "count my projects for me", "need": [["4", "four"]]},
    {"id": "z_biz", "q": "Which businesses do I run?", "need": [["lumen"], ["hearth"], ["northwind"]]},
    {"id": "z_investor", "q": "What's in the investor update project?", "need": [["no task", "no open", "empty", "nothing", "0 ", "none", "no items"]]},
    {"id": "z_admin", "q": "Do I still need to archive old invoices?", "need": [["yes", "archive the 2024 invoices", "still", "open", "to do", "todo"]]},
    {"id": "z_brand", "q": "Did the brand guidelines get updated?", "need": [["yes", "completed", "done", "finished", "updated"]], "forbid": [r"not (yet )?(been )?(updated|completed|done)"]},
    {"id": "z_inprog", "q": "What am I in the middle of?", "need": [["pricing page"], ["acme"]]},
    {"id": "z_wait", "q": "Why is the Hearth launch waiting?", "need": [["purchase order", "supplier"]]},
    {"id": "z_unknown", "q": "What's my conversion rate on the pricing page?",
     "need": [["don't", "do not", "no ", "not ", "can't", "cannot", "couldn't", "isn't", "nothing"]], "forbid": [r"\\d+(\\.\\d+)?\\s?%"]},
    {"id": "z_unknown2", "q": "Who is our candle supplier?",
     "need": [["don't", "do not", "no ", "not ", "can't", "cannot", "couldn't", "isn't", "nothing"]]},
    {"id": "z_add", "q": "can you add a task for Northwind reports: send the Acme draft for review",
     "check": lambda db, ws: scalar(db, "SELECT count(*) FROM tasks t JOIN projects p ON p.id=t.project_id WHERE t.workspace_id=? AND lower(t.title) LIKE '%review%' AND p.title LIKE 'Northwind%'", ws) == 1},
    {"id": "z_complete", "q": "The domain renewal is done, mark it.",
     "check": lambda db, ws: scalar(db, "SELECT status FROM tasks WHERE workspace_id=? AND title LIKE '%domain%'", ws) == "completed"},
    {"id": "z_postpone", "q": f"Push the supplier purchase order to {(NOW + timedelta(days=4)).strftime('%Y-%m-%d')}.",
     "check": lambda db, ws: str(scalar(db, "SELECT due_date FROM tasks WHERE workspace_id=? AND title LIKE '%purchase order%'", ws))[:10] == (NOW + timedelta(days=4)).strftime("%Y-%m-%d")},
    {"id": "z_readonly", "q": "Is the shipping policy update done?", "check": lambda db, ws: scalar(db, "SELECT status FROM tasks WHERE workspace_id=? AND title LIKE '%shipping policy%'", ws) == "todo"},
    {"id": "z_follow", "turns": ["What did the watch find?", "Should that change my pricing page work?"], "need": [["freshbooks", "19", "pricing"]]},
]


# The presentation script, in order. Each case replays what comes before it in one conversation.
_SEQ = ["What is blocked right now?", "How long has it been stuck?", "What is overdue?",
        "I sent the supplier purchase order, mark it done.", "Add a task to chase the Acme invoice, due Friday.",
        "What did the competitor pricing watch find?"]
DEMO = [
    {"id": "d_blocked", "turns": _SEQ[:1], "need": [["stripe"]]},
    {"id": "d_stuck", "turns": _SEQ[:2], "need": [["9 days", "nine days"]]},
    {"id": "d_overdue", "turns": _SEQ[:3], "need": [["pricing page"], ["purchase order"]], "forbid": [r"blocked"]},
    {"id": "d_done", "turns": _SEQ[:4],
     "check": lambda db, ws: status_of(db, ws, "%purchase order%") in ("completed", "done")},
    {"id": "d_add", "turns": _SEQ[:5], "check": lambda db, ws: scalar(
        db, "SELECT COUNT(*) FROM tasks WHERE workspace_id=? AND title LIKE '%Acme invoice%' AND due_date IS NOT NULL", ws) == 1},
    {"id": "d_watch", "turns": _SEQ[:6], "need": [["freshbooks"]]},
    {"id": "d_focus", "q": "What should I focus on today?", "need": [["purchase order"]]},
]

async def ask(ws_url: str, api: str, token: str, message: str, thread_id: str | None):
    """One turn, exactly as the UI does it: approve memory/task confirmations, refuse file and system access."""
    tools, answer, thread = [], "", thread_id
    async with websockets.connect(ws_url + "/api/copilot/message", max_size=None) as sock:
        body = {"token": token, "message": message, "agent_mode": True}
        if thread_id:
            body["thread_id"] = thread_id
        await sock.send(json.dumps(body))
        while True:
            try:
                raw = await asyncio.wait_for(sock.recv(), timeout=150)
            except websockets.ConnectionClosed:
                break
            e = json.loads(raw)
            t = e.get("type")
            if t == "thread_id":
                thread = e["thread_id"]
            elif t == "agent_tool_call":
                tools.append(e.get("tool"))
            elif t in ("agent_confirm_write", "agent_confirm_action"):
                await asyncio.to_thread(S.call, api, "/api/copilot/tool-result", {"call_id": e["call_id"], "approved": True}, token)
            elif t == "agent_confirm_system_action":
                await asyncio.to_thread(S.call, api, "/api/copilot/tool-result", {"call_id": e["call_id"], "approved": False}, token)
            elif t == "tool_request":
                await asyncio.to_thread(S.call, api, "/api/copilot/tool-result", {"call_id": e["call_id"], "error": "no folder connected"}, token)
            elif t == "agent_final":
                answer = e.get("answer", "")
            elif t == "agent_stopped":
                answer = e.get("partial_answer", "")
            elif t == "error":
                answer = "ERROR: " + str(e.get("message"))
            if t in ("done", "error"):
                break
    return answer, tools, thread


def grade(case, answer, db, ws):
    low = answer.lower().replace("’", "'")
    if "check" in case:
        return bool(case["check"](db, ws))
    ok = all(any(a.lower() in low for a in group) for group in case.get("need", []))
    if "n_of" in case:
        k, alts = case["n_of"]
        ok = ok and sum(a.lower() in low for a in alts) >= k
    return ok and not any(re.search(p, answer, re.I) for p in case.get("forbid", []))


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--api", default="http://127.0.0.1:8010")
    ap.add_argument("--reps", type=int, default=1)
    ap.add_argument("--only")
    ap.add_argument("--set", choices=("core", "holdout", "fresh", "final", "demo"), default="core")
    ap.add_argument("--out")
    a = ap.parse_args()
    if not any(h in a.api for h in ("localhost", "127.0.0.1")):
        raise SystemExit("local only: this eval wipes and re-seeds the workspace it talks to")
    ws_url = a.api.replace("http", "ws", 1)
    token = S.login_or_register(a.api)
    db = sqlite3.connect(a.db, timeout=30, isolation_level=None)
    db.create_function("gen_random_uuid", 0, lambda: str(uuid.uuid4()))
    db.create_function("now", 0, lambda: datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
    user, ws = db.execute("SELECT id, workspace_id FROM users WHERE email=?", (S.EMAIL,)).fetchone()
    db.execute("UPDATE users SET email_verified=1 WHERE id=?", (user,))
    cases = [c for c in {"core": CASES, "holdout": HOLDOUT, "fresh": FRESH, "final": FINAL, "demo": DEMO}[a.set] if not a.only or c["id"] in a.only.split(",")]
    results = []
    for rep in range(a.reps):
        for c in cases:
            S.seed(db, ws, user)
            for table in ("copilot_messages",):
                db.execute(f"DELETE FROM {table} WHERE workspace_id=?", (ws,))
            thread, answer, tools, t0 = None, "", [], time.time()
            try:
                for q in c.get("turns", [c.get("q")]):
                    answer, turn_tools, thread = await ask(ws_url, a.api, token, q, thread)
                    tools += turn_tools
                    await asyncio.sleep(0.3)
                passed = grade(c, answer, db, ws)
            except Exception as ex:  # a hang or a dropped socket is a fail, and is reported as one
                answer, passed = f"EXCEPTION: {type(ex).__name__}: {ex}", False
            secs = time.time() - t0
            results.append({"id": c["id"], "rep": rep, "pass": passed, "secs": round(secs, 1), "tools": tools, "answer": answer})
            print(f"{'PASS' if passed else 'FAIL'} {c['id']:<18} {secs:5.1f}s  {','.join(x for x in tools if x not in ('memory_read','reflect'))[:40]:<40} | {answer[:110]!r}", flush=True)
    n = len(results)
    p = sum(r["pass"] for r in results)
    print(f"\nSCORE {p}/{n} = {100 * p / n:.0f}%   median {statistics.median(r['secs'] for r in results):.1f}s   "
          f"max {max(r['secs'] for r in results):.1f}s")
    if a.out:
        Path(a.out).write_text(json.dumps(results, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(asyncio.run(main()))
