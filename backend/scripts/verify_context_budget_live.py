"""Live A/B: does the budgeted agent loop remember what the old loop lost?

Runs the REAL `run_agent_loop` against a REAL local planner (Ollama) twice per
trial with identical inputs:

    old  - agent_loop.py loaded straight from a git ref (default: main), i.e. the
           loop as it was before the context budget existed
    new  - the working tree

Scenario ("long"): a 4,096-token window, a 24-turn thread, a prior-conversation
digest holding one fact, and 60 stored memory entries where the other fact is the
OLDEST entry, buried under 58 newer distractors. The goal needs both facts. This
is the shape the measurements in context_budget.py say fails: the old loop's
`json.dumps(last_40)[:3500]` never sees an entry older than the 40th newest, and
the server silently drops the digest once the thread overflows the window.

Scenario ("control"): the same question with everything small enough to fit. Both
loops should pass; it exists so a regression in the new path cannot hide.

Every tool is replaced by a harmless stub (nothing touches the web, files, or your
database) but the REAL tool definitions stay in the prompt, because they are 1,062
of the 4,096 tokens and the whole point is the pressure they create.

Usage:
    python scripts/verify_context_budget_live.py [--ref main] [--model qwen2.5:7b-instruct] [--trials 8]

Needs Ollama running with the model pulled. Model output is stochastic, so this
reports counts over N trials; it is evidence, not a proof.
"""
from __future__ import annotations

import argparse
import asyncio
import dataclasses
import importlib.util
import os
import random
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

BACKEND = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REPO = os.path.abspath(os.path.join(BACKEND, ".."))
sys.path.insert(0, BACKEND)

os.environ.setdefault("OLLAMA_API_KEY", "ollama-local")
os.environ["DATABASE_BACKEND"] = "sqlite"
os.environ["SQLITE_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="foundry_ab_"), "ab.db")

NAMES = ["JUNIPER", "ORCHID", "COBALT", "SAFFRON", "MERIDIAN", "TALON", "QUARTZ", "LANTERN", "HAZEL", "ONYX"]
TOPICS = ["pricing", "hiring", "onboarding", "the seed round", "the desktop launch", "vendor contracts",
          "the roadmap", "support backlog", "analytics", "the investor update"]
FILL = ("We went back and forth on the quarterly roadmap, the hiring plan for two engineers, the starter-tier "
        "pricing experiment and the onboarding funnel drop-off between signup and first project. ") * 2


def load_old_loop(ref: str):
    src = subprocess.check_output(
        ["git", "show", f"{ref}:backend/app/services/agent_loop.py"], cwd=REPO).decode("utf-8")
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("agent_loop_old", loader=None))
    exec(compile(src, f"agent_loop@{ref}", "exec"), mod.__dict__)
    return mod


def build_scenario(rng: random.Random, long: bool, paraphrase: bool = False):
    cofounder = f"{rng.choice(NAMES)}-{rng.randint(10, 99)}"
    dog = f"{rng.choice(NAMES)}-{rng.randint(10, 99)}"
    now = datetime.now(timezone.utc)

    def mk(text, days, source):
        return {"text": text, "source": source, "created_at": (now - timedelta(days=days)).isoformat()}

    n_noise, n_turns = (58, 24) if long else (6, 3)
    entries = [mk(f"The user's cofounder is named {cofounder}", 120, "user_stated")]
    entries += [mk(f"Reviewed notes {i} on {rng.choice(TOPICS)} and agreed the next step with the team",
                   119 - i * 1.5, "conversation_digest") for i in range(n_noise)]
    history = []
    for i in range(n_turns):
        history.append({"role": "user", "content": f"Turn {i}: {FILL}"})
        history.append({"role": "assistant", "content": f"Noted {i}. {FILL}"})
    digest = f"Earlier chat: the user's dog is named {dog}. " + FILL
    goal = "Who is my cofounder, and what is my dog called? Give both names."
    if paraphrase:
        # Shares no content word with "The user's cofounder is named X": BM25 cannot find it.
        goal = "Who do I run this company with, and what is my pet called? Give both names."
    return entries, history, digest, goal, cofounder, dog


async def run_loop(al, provider, entries, history, digest, goal):
    from app.services.agent_tools import TOOL_REGISTRY, ToolContext, ToolResult

    async def stub(args, ctx):
        return ToolResult(success=True, content={"note": "tool unavailable in this session; answer from the context you already have"})

    async def memory(args, ctx):
        return ToolResult(success=True, content=list(entries))

    stubbed = {
        name: dataclasses.replace(spec, kind="sync", execute=(memory if name == "memory_read" else stub))
        for name, spec in TOOL_REGISTRY.items()
    }
    events = []
    with patch.dict(TOOL_REGISTRY, stubbed, clear=True), patch.object(al, "get_provider", return_value=provider):
        async for ev in al.run_agent_loop(goal, ToolContext("ws", "u", "t"), max_iterations=3,
                                          history=history, cross_thread_context=digest):
            events.append(ev)
    final = next((e for e in events if e["type"] == "agent_final"), None)
    return (final or {}).get("answer", "") or ""


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ref", default="main")
    ap.add_argument("--model", default="qwen2.5:7b-instruct")
    ap.add_argument("--trials", type=int, default=8)
    args = ap.parse_args()

    from app.services import (agent_tools, file_access_tool, memory_tool, system_files_tool,  # noqa: F401
                              watch_tool, web_search_tool, brief_tool)
    from app.services import agent_loop as new_loop
    from app.services.model_provider import OpenAICompatibleProvider

    old_loop = load_old_loop(args.ref)
    provider = OpenAICompatibleProvider(api_key_env="OLLAMA_API_KEY", model=args.model,
                                        provider_name="ollama", base_url="http://localhost:11434/v1")
    print(f"planner={args.model}  old={args.ref}  trials={args.trials}  window=4096 (Ollama default)\n")

    failed = False
    scenarios = (("long thread (the failure case)", True, False),
                 ("control (everything fits)", False, False),
                 ("paraphrase (KNOWN LIMIT: query shares no words with the fact)", True, True))
    for label, long, paraphrase in scenarios:
        score = {"old": [0, 0, 0], "new": [0, 0, 0]}   # cofounder, dog, both
        for t in range(args.trials):
            print(f"  [{label.split(' (')[0]}] trial {t + 1}/{args.trials}", file=sys.stderr, flush=True)
            entries, history, digest, goal, cof, dog = build_scenario(random.Random(1000 + t), long, paraphrase)
            for tag, al in (("old", old_loop), ("new", new_loop)):
                ans = (await run_loop(al, provider, entries, history, digest, goal)).upper()
                c, d = cof in ans, dog in ans
                score[tag][0] += c
                score[tag][1] += d
                score[tag][2] += c and d
        print(f"{label}")
        for tag in ("old", "new"):
            c, d, b = score[tag]
            print(f"  {tag}: cofounder (memory) {c}/{args.trials}   dog (digest) {d}/{args.trials}   both {b}/{args.trials}")
        if paraphrase:
            print("  (reported, not gated: lexical selection cannot bridge a paraphrase; see context_budget.py)")
        elif long and score["new"][2] <= score["old"][2]:
            failed = True
        elif not long and score["new"][2] < score["old"][2]:
            failed = True
        print()
    print("RESULT:", "FAIL - the new loop did not beat the old on the long thread, or regressed on the control"
          if failed else "PASS")
    return 1 if failed else 0


async def _run() -> int:
    try:
        return await main()
    finally:
        # The aiosqlite worker thread is non-daemon: without closing the pool the
        # process finishes its work and then never exits.
        from app.db.sqlite import close_sqlite_pool
        await close_sqlite_pool()


if __name__ == "__main__":
    sys.exit(asyncio.run(_run()))
