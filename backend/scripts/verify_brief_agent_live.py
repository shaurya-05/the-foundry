"""Does H3RO answer "what should I focus on?" from the founder's real work, or improvise?

Runs the REAL agent loop on a REAL local planner (Ollama) against a demo workspace seeded by
scripts/seed_demo_workspace.py, twice per trial:

    with     the daily_brief tool registered (what ships)
    without  the same loop with that one tool removed (what H3RO could do before)

and counts, over N trials each, whether the answer is GROUNDED: it names something that is really
in the workspace (a task, the repo, the watch finding). Every other tool is replaced by a harmless
stub, so nothing touches the web or your files; memory_read and daily_brief are the real ones.

Model output is stochastic: this reports counts over N trials. It is evidence, not a proof.

Usage:
    python scripts/verify_brief_agent_live.py --db path/to/foundry.db [--trials 6] [--model qwen2.5:7b-instruct]
"""
from __future__ import annotations

import argparse
import asyncio
import dataclasses
import os
import re
import sqlite3
import sys
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, HERE)

GOAL = "What should I focus on this week?"
# Facts that exist ONLY in the brief's sources (task titles, the blocked task, the watch finding, the repo
# and its measured ages), never in memory. The first version of this check also counted "purchase order",
# "Hearth" and "supplier", which are in the seeded MEMORY too, so the baseline scored 6/6 without the tool
# and the check could not tell the two arms apart. A metric that cannot fail is not a metric.
REAL = ("pricing page", "stripe", "freshbooks", "the-foundry", "apple-design", "58 days", "57 days", "84 days",
        # present only in the watch finding / task rows, not in the seeded memory:
        "competitor pricing", "studio invoicing", "19 dollars", "$19", "days overdue", "7 days", "blocked for 9")


# EDITORIALISING: a sentence that asserts a reason or a consequence the brief never stated ("the order is
# critical for your seed round", "this will help you make strategic decisions"). Two true facts joined into
# an unsupported conclusion is the exact failure the product claims not to commit, so it gets its own
# count. The brief's own "why" lines contain none of these markers, so echoing the brief never trips it.
_EDITORIAL = re.compile(
    r"\b(critical|crucial|essential|vital|key to|important (?:for|to)|will help|helps? (?:you|in|with)|"
    r"in order to|so that|because|ensure|ensuring|ensures|strategic|keep(?:s|ing)? you on track|"
    r"to avoid|which (?:is|are) (?:critical|important|essential))\b", re.I)


def editorial_sentences(answer: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+|\n+", answer)
    return [p.strip() for p in parts if p.strip() and _EDITORIAL.search(p)]


def calibrate_editorial() -> None:
    """The detector against known answers, before any number from it is believed."""
    must_flag = [
        "The supplier purchase order is critical for your seed round timeline, and staying informed will help in making strategic decisions.",
        "Do this first because the deadline already passed.",
        "This ensures you stay on track.",
    ]
    must_pass = [
        'Finish or re-date "Send Hearth supplier purchase order" - 3 days overdue.',
        'Read the new finding on "competitor pricing for studio invoicing tools" - A watch you set found something new.',
        "Based on the daily brief from the system, you should focus on:",
        "Blocked for 9 days: Go live on Stripe billing.",
    ]
    for s in must_flag:
        assert editorial_sentences(s), f"detector missed a known editorial sentence: {s!r}"
    for s in must_pass:
        assert not editorial_sentences(s), f"detector flagged a known-clean sentence: {s!r}"


async def run(al, provider, ctx, drop_brief: bool):
    from app.services.agent_tools import TOOL_REGISTRY, ToolResult

    async def stub(args, c):
        return ToolResult(success=True, content={"note": "tool unavailable in this session; answer from what you have"})

    keep = {"memory_read", "daily_brief"}
    reg = {}
    for name, spec in TOOL_REGISTRY.items():
        if drop_brief and name == "daily_brief":
            continue
        reg[name] = spec if name in keep else dataclasses.replace(spec, kind="sync", execute=stub)
    events = []
    with patch.dict(TOOL_REGISTRY, reg, clear=True), patch.object(al, "get_provider", return_value=provider):
        async for ev in al.run_agent_loop(GOAL, ctx, max_iterations=5, history=[], cross_thread_context=None):
            events.append(ev)
    called = [e.get("tool") for e in events if e["type"] == "agent_tool_call"]
    final = next((e for e in events if e["type"] == "agent_final"), None)
    return called, (final or {}).get("answer", "") or ""


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", required=True)
    ap.add_argument("--trials", type=int, default=6)
    ap.add_argument("--model", default="qwen2.5:7b-instruct")
    a = ap.parse_args()

    os.environ.update({"DATABASE_BACKEND": "sqlite", "SQLITE_DB_PATH": a.db, "ENABLE_LOCAL_REPOS": "1",
                       "OLLAMA_API_KEY": os.environ.get("OLLAMA_API_KEY", "ollama-local"), "BRIEF_USE_LLM": "0"})
    import seed_demo_workspace as sd
    from app.services import (agent_tools, brief_tool, file_access_tool, memory_tool, system_files_tool,  # noqa: F401
                              watch_tool, web_search_tool)
    from app.services import agent_loop as al
    from app.services.agent_tools import ToolContext
    from app.services.model_provider import OpenAICompatibleProvider

    db = sqlite3.connect(a.db)
    user, ws = db.execute("SELECT id, workspace_id FROM users WHERE email=?", (sd.EMAIL,)).fetchone()
    db.close()
    ctx = ToolContext(ws, user, "t")
    provider = OpenAICompatibleProvider(api_key_env="OLLAMA_API_KEY", model=a.model, provider_name="ollama",
                                        base_url="http://localhost:11434/v1")
    calibrate_editorial()
    print("editorial-sentence detector: calibrated against known answers")
    print(f'planner={a.model}  trials={a.trials}  question: "{GOAL}"\n')
    summary = {}
    for label, drop in (("without daily_brief", True), ("WITH daily_brief", False)):
        grounded = called_brief = editorial = 0
        sample = None
        examples: list[str] = []
        for i in range(a.trials):
            called, answer = await run(al, provider, ctx, drop)
            low = answer.lower()
            hit = [w for w in REAL if w in low]
            ed = editorial_sentences(answer)
            grounded += bool(hit)
            editorial += bool(ed)
            examples += ed[:1]
            called_brief += "daily_brief" in called
            sample = sample or (called, answer)
            print(f"  [{label}] trial {i + 1}: tools={called} brief-only facts={hit} editorial={len(ed)}", flush=True)
        summary[label] = (grounded, called_brief, editorial, examples, sample)
    print()
    for label, (g, c, ed, ex, s) in summary.items():
        print(f"{label:22s} grounded {g}/{a.trials}   called daily_brief {c}/{a.trials}   "
              f"answers that add their own reasons {ed}/{a.trials}")
        for e in ex[:3]:
            print(f"   added: {e[:200]!r}")
        print(f"   sample: {s[1][:330].strip()!r}\n")
    return 0


async def _run() -> int:
    try:
        return await main()
    finally:
        from app.db.sqlite import close_sqlite_pool
        await close_sqlite_pool()


if __name__ == "__main__":
    sys.exit(asyncio.run(_run()))
