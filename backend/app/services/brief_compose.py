"""Compose a brief from signals. Deterministic first; a model may only rephrase.

The design rule: the brief must not lie and must not fail.

  * Not lie. Every line is a Signal built from real rows, so every claim has evidence. The
    optional model pass can only choose and phrase the top actions; anything it writes is
    checked against the signals it cites, and a number, name or link that is not in them
    gets that action rejected. A model that invents a deadline does not reach the founder.
  * Not fail. The deterministic brief is complete without a model. If the provider is
    absent, slow, malformed or dishonest, the founder gets the deterministic text, and the
    brief says which one it was (`generated_by`).

The model is a voice layer on top of a ranking that does not need it.
"""
from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime
from typing import Any, Optional

from app.services.brief_signals import _NUM, Signal, plural

MAX_NEXT = 3
MAX_NEEDS = 8
MAX_PER_KIND = 2
LLM_FACTS = 8
LLM_TIMEOUT_S = 45.0     # handed to the provider as its own HTTP timeout
LLM_GRACE_S = 5.0        # the outer guard waits this much longer, so a hung provider can't hang the page
_ENTITY = re.compile(r"\b[A-Z][A-Za-z0-9_\-]{2,}\b")
_ALLOWED_WORDS = {"H3RO", "Today", "Finish", "Merge", "Unblock", "Decide", "Triage", "Commit", "Read", "Pick",
                  "Break", "Close", "Review", "Ship", "Park", "Start", "Fix", "Reply", "Schedule"}


def pick_next(signals: list[Signal]) -> list[Signal]:
    chosen: list[Signal] = []
    per_kind: dict[str, int] = {}
    for s in sorted(signals, key=lambda s: -s.score):
        if not s.next_text or per_kind.get(s.kind, 0) >= MAX_PER_KIND:
            continue
        chosen.append(s)
        per_kind[s.kind] = per_kind.get(s.kind, 0) + 1
        if len(chosen) == MAX_NEXT:
            break
    return chosen


def _action_dict(s: Signal) -> dict:
    return {"id": s.id, "text": s.next_text, "why": s.next_why, "signal_ids": [s.id], "action": s.action}


def build_deterministic(signals: list[Signal], *, now: datetime, coverage: dict) -> dict:
    needs = sorted((s for s in signals if s.severity != "info"), key=lambda s: -s.score)
    moving = [s for s in signals if s.kind in ("progress", "repo_momentum")]
    remembered = [s for s in signals if s.kind == "memory"]
    nxt = pick_next(signals)

    if needs:
        top = nxt[0].next_text if nxt else needs[0].title
        n = len(needs)
        headline = f"{plural(n, 'thing')} {'needs' if n == 1 else 'need'} you. Start here: {top}."
    elif moving or remembered:
        headline = "Nothing needs you right now. " + (moving[0].title + "." if moving else "")
    else:
        headline = "I don't know your work yet, so there is nothing to brief. Here is how to change that."

    thin = not needs and not moving
    setup = []
    if thin:
        setup = [
            {"id": "setup:tell", "text": "Tell me what you're working on and what matters this month",
             "why": "I remember it, and it shapes every brief after this one"},
            {"id": "setup:tasks", "text": "Add your next three tasks, with dates for the ones that have them",
             "why": "Overdue and idle work is the first thing I can warn you about"},
        ]
        if coverage.get("local_repos_enabled"):
            setup.append({"id": "setup:repo", "text": "Point me at a repo folder",
                          "why": "I read commits and unmerged branches on this machine, nothing leaves it"})

    return {
        "date": now.date().isoformat(),
        "headline": headline,
        "next_actions": [_action_dict(s) for s in nxt],
        "sections": [
            {"key": "needs", "title": "Needs you", "items": [s.public() for s in needs[:MAX_NEEDS]]},
            {"key": "moving", "title": "Moving", "items": [s.public() for s in moving]},
            {"key": "remembered", "title": "Remembered", "items": [s.public() for s in remembered]},
        ],
        "setup": setup,
        "coverage": coverage,
        "generated_by": "deterministic",
    }


# ─── The optional model pass, and the validator that makes it safe ───────────
def _extract_json(text: str) -> Optional[dict]:
    """First balanced {...} object in the text. Small models wrap JSON in prose or fences."""
    start = text.find("{")
    while start != -1:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                esc = (ch == "\\") and not esc
                if ch == '"' and not esc:
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(text[start:i + 1])
                        return obj if isinstance(obj, dict) else None
                    except ValueError:
                        break
        start = text.find("{", start + 1)
    return None


def _blob(sigs: list[Signal]) -> str:
    return " ".join(s.title + " " + s.detail + " " + s.next_text + " " + s.label + " " +
                    " ".join(str(e.get("ref", "")) for e in s.evidence) for s in sigs)


def _grounded(text: str, allowed_numbers: set[str], source_blob: str, allow_counts: int = 0) -> bool:
    if "://" in text or "www." in text:
        return False
    for n in _NUM.findall(text):
        if n not in allowed_numbers and not (n.isdigit() and 1 <= int(n) <= allow_counts):
            return False
    words = text.split()
    for w in _ENTITY.findall(" ".join(words[1:])):        # the first word is capitalised by grammar
        if w not in source_blob and w not in _ALLOWED_WORDS:
            return False
    return True


def validate_llm(raw: str, shown: list[Signal], reasons: Optional[list[str]] = None) -> Optional[dict]:
    """Return {"headline": str|None, "actions": [...]} containing only what is grounded, or None.

    Per action: ids must be real, numbers must come from the cited signals, names must appear
    in them, no links. An action that fails is dropped on its own; if none survive, the whole
    pass is rejected and the deterministic brief stands.
    """
    def why_not(reason: str) -> None:
        if reasons is not None:
            reasons.append(reason)

    obj = _extract_json(raw or "")
    if not obj:
        why_not("not_json")
        return None
    by_id = {s.id: s for s in shown}
    actions = []
    for a in (obj.get("actions") or [])[:MAX_NEXT]:
        if not isinstance(a, dict):
            why_not("action_not_object")
            continue
        ids = a.get("ids") or a.get("signal_ids")
        text, why = a.get("text"), a.get("why") or ""
        if not (isinstance(ids, list) and ids and all(isinstance(i, str) and i in by_id for i in ids)):
            why_not("unknown_or_missing_ids")
            continue
        if not (isinstance(text, str) and 1 <= len(text) <= 180 and isinstance(why, str) and len(why) <= 140):
            why_not("bad_length")
            continue
        cited = [by_id[i] for i in ids]
        numbers = set().union(*(s.numbers() for s in cited))
        blob = _blob(cited)
        if not (_grounded(text, numbers, blob) and _grounded(why, numbers, blob)):
            why_not("ungrounded_number_name_or_link")
            continue
        actions.append({"id": ids[0], "text": text.strip(), "why": why.strip(), "signal_ids": ids,
                        "action": next((by_id[i].action for i in ids if by_id[i].action), None)})
    if not actions:
        why_not("no_action_survived")
        return None
    headline = obj.get("headline")
    if isinstance(headline, str) and 1 <= len(headline) <= 200:
        allowed = set().union(*(s.numbers() for s in shown))
        if not _grounded(headline, allowed, _blob(shown), allow_counts=len(shown)):
            headline = None
    else:
        headline = None
    return {"headline": headline, "actions": actions}


def llm_messages(shown: list[Signal]) -> list[dict]:
    facts = [{"id": s.id, "fact": s.title, "do": s.next_text, "because": s.next_why} for s in shown]
    system = ("You are H3RO, a dry, composed chief of staff. You are rewording a founder's morning brief. "
              "Use ONLY the facts you are given. Never add a number, name, date or link that is not in them. "
              "Reply with JSON only, no prose.")
    user = ("FACTS:\n" + json.dumps(facts, ensure_ascii=False) +
            '\n\nReturn exactly: {"actions": [{"ids": ["<fact id>"], '
            '"text": "<imperative sentence, at most 18 words>", "why": "<at most 14 words>"}]}\n'
            "Give 1 to 3 actions, the one the founder should do first at the top. Cite the fact id(s) each action comes from.")
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


async def polish_with_llm(brief: dict, signals: list[Signal], provider: Any,
                          reasons: Optional[list[str]] = None) -> Optional[dict]:
    """The brief with a model-phrased headline and actions, or None if anything is off.
    `reasons` (optional) collects why a pass was rejected, for evaluation and logs."""
    shown = [s for s in sorted(signals, key=lambda s: -s.score) if s.next_text][:LLM_FACTS]
    if not shown or provider is None:
        return None
    try:
        if not provider.is_configured():
            return None

        async def _call() -> str:
            text = ""
            async for chunk in provider.complete(llm_messages(shown), tools=None, stream=False,
                                                 max_tokens=420, timeout_s=LLM_TIMEOUT_S):
                if getattr(chunk, "is_final", False):
                    text = getattr(chunk, "content", "") or ""
            return text

        raw = await asyncio.wait_for(_call(), timeout=LLM_TIMEOUT_S + LLM_GRACE_S)
    except Exception as e:
        if reasons is not None:
            reasons.append("provider_error:" + type(e).__name__)
        return None
    checked = validate_llm(raw, shown, reasons)
    if not checked:
        return None
    out = dict(brief)
    # Never fewer actions than the rule-based brief. The validator may drop a sloppy model action; the
    # founder should not pay for that with a shorter list, so unused rule-based actions fill the gap.
    covered = {i for a in checked["actions"] for i in a["signal_ids"]}
    spare = [a for a in brief.get("next_actions", []) if a["id"] not in covered]
    out["next_actions"] = checked["actions"] + spare[:max(0, len(brief.get("next_actions", [])) - len(checked["actions"]))]
    # The headline is NEVER taken from the model. Measured (scripts/evaluate_brief_llm.py, same signals,
    # qwen2.5 7B 10 runs / 14B 8 runs): the deterministic headline names a count and the top action
    # every time; the model's was specific in 0/10 and 2/8 runs ("Prioritize overdue and idle tasks").
    out["generated_by"] = "llm"
    return out


def render_speech(brief: dict) -> str:
    """The brief as something to say aloud: short sentences, no markup, no ids."""
    try:
        day = datetime.fromisoformat(brief["date"]).strftime("%A")
    except (KeyError, ValueError):
        day = "today"
    parts = [f"Here's your brief for {day}.", brief.get("headline", "").rstrip(".") + "."]
    for i, a in enumerate(brief.get("next_actions", [])[:MAX_NEXT]):
        lead = ("First", "Then", "And")[i]
        why = f" {a['why'].rstrip('.')}." if a.get("why") else ""
        parts.append(f"{lead}: {a['text'].rstrip('.')}.{why}")
    if not brief.get("next_actions") and brief.get("setup"):
        parts.append("To start: " + brief["setup"][0]["text"].rstrip(".") + ".")
    return " ".join(p for p in parts if p.strip())
