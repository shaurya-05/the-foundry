"""Does the model pass make the brief better, or only different? Measure it.

The deterministic brief is complete without a model, so a model earns its place only by being
BETTER: as specific, as fast, and reliably accepted by the validator. This runs the model pass N
times over the same real signals, per model, and reports:

  accepted     the validator let it through (otherwise the deterministic brief is shown anyway)
  latency      wall time of the model call
  specific     of the actions that CAN name something (a quoted task, a repo, a project), how many do.
               The deterministic brief is 100% by construction; a model that blurs "Finish or re-date
               'Send supplier purchase order'" into "address urgent tasks" is honest but worse.
  headline     whether the headline names a number or an entity from the top signals
  reasons      why rejected passes were rejected

Usage:
    python scripts/evaluate_brief_llm.py --db path/to/foundry.db --model qwen2.5:7b-instruct --runs 10
Needs a local SQLite backend database seeded by scripts/seed_demo_workspace.py, and Ollama.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import re
import sqlite3
import statistics
import sys
import time
from collections import Counter
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, HERE)

_QUOTED = re.compile(r'"([^"]+)"')
_NOISE = {"the", "and", "for", "with", "has", "have", "not", "task", "tasks", "project", "from", "that", "this"}


def entities(sig) -> set[str]:
    """Words that only THIS signal could contribute: quoted titles, its label."""
    words: set[str] = set()
    for q in _QUOTED.findall(sig.title):
        words |= {w.lower() for w in re.findall(r"[A-Za-z0-9\-]{3,}", q)}
    words |= {w.lower() for w in re.findall(r"[A-Za-z0-9\-]{3,}", sig.label or "")}
    return words - _NOISE


def specificity(actions: list[dict], by_id: dict) -> tuple[int, int]:
    """(specific, eligible): eligible = actions whose cited signals have any entity to name."""
    spec = elig = 0
    for a in actions:
        ents = set().union(*(entities(by_id[i]) for i in a["signal_ids"] if i in by_id))
        if not ents:
            continue
        elig += 1
        if ents & {w.lower() for w in re.findall(r"[A-Za-z0-9\-]{3,}", a["text"])}:
            spec += 1
    return spec, elig


def headline_specific(headline: str, top: list) -> bool:
    ents = set().union(*(entities(s) for s in top)) if top else set()
    return bool(re.search(r"\d", headline)) or bool(ents & {w.lower() for w in re.findall(r"[A-Za-z0-9\-]{3,}", headline)})


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", required=True)
    ap.add_argument("--model", default="qwen2.5:7b-instruct")
    ap.add_argument("--runs", type=int, default=10)
    ap.add_argument("--base-url", default="http://localhost:11434/v1")
    a = ap.parse_args()

    os.environ.update({"DATABASE_BACKEND": "sqlite", "SQLITE_DB_PATH": a.db, "ENABLE_LOCAL_REPOS": "1",
                       "OLLAMA_API_KEY": os.environ.get("OLLAMA_API_KEY", "ollama-local")})
    import seed_demo_workspace as sd
    from app.services import brief_compose as bc
    from app.services import brief_service as svc
    from app.services.model_provider import OpenAICompatibleProvider

    db = sqlite3.connect(a.db)
    user, ws = db.execute("SELECT id, workspace_id FROM users WHERE email=?", (sd.EMAIL,)).fetchone()
    db.close()

    now = datetime.now(timezone.utc)
    signals, coverage = await svc.collect_signals(ws, user, now)
    by_id = {s.id: s for s in signals}
    base = bc.build_deterministic(signals, now=now, coverage=coverage)
    top = [by_id[a_["id"]] for a_ in base["next_actions"] if a_["id"] in by_id]
    d_spec, d_elig = specificity(base["next_actions"], by_id)
    print(f"{len(signals)} signals; deterministic baseline: specific {d_spec}/{d_elig} actions, "
          f"headline specific={headline_specific(base['headline'], top)}")
    print(f"  deterministic headline: {base['headline']}\n")

    provider = OpenAICompatibleProvider(api_key_env="OLLAMA_API_KEY", model=a.model, provider_name="ollama", base_url=a.base_url)
    ok, lat, spec, elig, head, reasons, sample = 0, [], 0, 0, 0, Counter(), None
    for i in range(a.runs):
        why: list[str] = []
        t = time.monotonic()
        out = await bc.polish_with_llm(base, signals, provider, reasons=why)
        lat.append(time.monotonic() - t)
        if out:
            ok += 1
            s_, e_ = specificity(out["next_actions"], by_id)
            spec, elig = spec + s_, elig + e_
            head += headline_specific(out["headline"], top)
            sample = sample or out
        reasons.update(why)
        print(f"  run {i + 1:2d}: {'accepted' if out else 'REJECTED':8s} {lat[-1]:5.1f}s  {why[:2] if why else ''}", flush=True)

    print(f"\n{a.model}  runs={a.runs}")
    print(f"  accepted by the validator : {ok}/{a.runs}")
    print(f"  latency                   : median {statistics.median(lat):.1f}s, max {max(lat):.1f}s")
    print(f"  actions that name the thing: {spec}/{elig}" + (f" ({round(100 * spec / elig)}%)" if elig else "")
          + f"   [deterministic: {d_spec}/{d_elig}]")
    print(f"  headline is specific      : {head}/{ok}" if ok else "  headline is specific      : n/a")
    print(f"  rejection reasons         : {dict(reasons) or 'none'}")
    if sample:
        print(f"  sample headline           : {sample['headline']}")
        for act in sample["next_actions"]:
            print(f"  sample action             : {act['text']}   [{act['why']}]")
    return 0


async def _run() -> int:
    try:
        return await main()
    finally:
        # The aiosqlite worker thread is non-daemon: without closing the pool the process finishes its
        # work and then never exits.
        from app.db.sqlite import close_sqlite_pool
        await close_sqlite_pool()


if __name__ == "__main__":
    sys.exit(asyncio.run(_run()))
