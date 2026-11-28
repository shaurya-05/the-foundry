"""Token-budgeted assembly of the planner's learned context (contract MK-5).

WHY THIS EXISTS -- measured on this deployment, not assumed
-----------------------------------------------------------
The local planner (Ollama, qwen2.5) runs with a 4,096-token window
(`ollama ps` -> context_length 4096). Ollama truncates an over-long prompt
silently, keeping the system message and the NEWEST turns and dropping the
OLDEST first. Measurements (backend/scripts/measure_context_window.py):

  1. Fixed overhead: the agent system prompt (~1,170 tok) plus 10 tool
     definitions (~1,060 tok as Ollama renders them) is ~2,215 tokens, 54% of
     the window before the user says a word.
  2. Eviction order: with a prior-conversation digest placed right after the
     system message, recall of a digest fact fell from 7/8 (inside the window)
     to 0/8 (past it) while the newest slot stayed 8/8. The learned context is
     exactly what silent truncation removes first.
  3. Representation cost: the old memory injection was `json.dumps(entries)`
     cut at 3,500 chars. 40 entries as JSON measured ~2,300 tokens (58 per
     entry: keys, braces, ISO timestamps), and the character cut sliced the END
     of a chronologically ordered list, so it removed the NEWEST entries.

So the old behaviour was: learned memory is the first casualty of a long thread,
nobody is told, and the part that survives is the oldest part.

This module replaces silent server-side truncation with deliberate,
priority-aware shedding that is reported, never hidden (MK-5: "the caller is
told how much did not fit").

Everything here is pure and deterministic: no I/O, no clock unless `now` is
omitted. The selection weights are PRIORS, not fitted values -- see
select_memory. The token estimator, by contrast, IS fitted -- see below.
"""
from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from typing import Any, Collection, Iterable, Optional

# ─── Token estimation ────────────────────────────────────────────────────────
# A single chars-per-token ratio per "kind of text" does not work. The first
# version of this module used one (prose 4.2, json 2.2, code 2.8) and, measured
# against the real qwen2.5 tokenizer on 13 texts, it ran from 0.24x to 1.90x of
# the true count: it undercounted digit-heavy text by up to 4x (unsafe) AND
# priced the tool schemas at 1.9x (wasteful -- the budgeter then shed memory the
# window could easily hold). Qwen tokenizes EVERY DIGIT separately, so digits
# dominate cost in a way chars/token cannot express.
#
# The estimator below is a least-squares fit on text features. The first four
# weights were fitted on 13 English/code/JSON/YAML texts (leave-one-out est/true
# 0.88 - 1.07, mean 1.00). The non-ASCII weight is NOT fitted: it is a conservative
# prior from separate measurements (CJK ~0.6, emoji 1.0 tokens/char). The estimator
# is English-calibrated: measured Spanish/French/German undercount by up to ~7%
# before the margin, because the tokenizer is less efficient on them. Treating
# accented letters as part of a word was tried and is WORSE (French 0.76x), since
# the tokenizer splits at accents. SAFETY_MARGIN 1.18 is the smallest round value
# that brings the worst measured text (Spanish) to ~0.99; the 400-token output
# reserve in agent_loop (~3x a spoken answer) absorbs the remainder. The gate is
# `scripts/measure_context_window.py calibrate` (fails if any text undercounts by
# more than 3%). Re-run it when the planner model family changes; other tokenizers
# are covered only by the margin.
_ALPHA = re.compile(r"[A-Za-z]+")
_DIGIT = re.compile(r"[0-9]")
_ASCII_PUNCT = re.compile(r"[!-/:-@\[-`{-~]")
_NON_ASCII = re.compile(r"[^\x00-\x7f]")
W_PIECE, W_DIGIT, W_PUNCT, W_NEWLINE, W_NON_ASCII = 0.948, 1.21, 0.497, 1.162, 1.0
SAFETY_MARGIN = 1.18
PER_MESSAGE_OVERHEAD = 5   # chat-template role markers, per message


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    pieces = sum(-(-len(w) // 7) for w in _ALPHA.findall(text))   # ceil(len/7)
    raw = (W_PIECE * pieces
           + W_DIGIT * len(_DIGIT.findall(text))
           + W_PUNCT * len(_ASCII_PUNCT.findall(text))
           + W_NEWLINE * text.count("\n")
           + W_NON_ASCII * len(_NON_ASCII.findall(text)))
    return math.ceil(raw * SAFETY_MARGIN)


def message_tokens(msg: dict[str, Any]) -> int:
    return PER_MESSAGE_OVERHEAD + estimate_tokens(msg.get("content") or "")


# ─── Memory selection ────────────────────────────────────────────────────────
_STOP = frozenset(
    "a an and are as at be but by for from has have i if in into is it its me my "
    "of on or our so that the their them then there these they this to us was we "
    "were what when where which who will with you your about can could should would "
    "do does did not no yes".split()
)
_WORD = re.compile(r"[a-z0-9][a-z0-9'\-]*")

# Priors for provenance. user_stated is the founder's own word; a digest is a
# system summary of a whole conversation (information-dense but second-hand);
# agent_inferred is the agent's guess and has not necessarily been confirmed
# (the contract's `confirmed` flag is not stored yet). These order the sources
# sensibly; they are not measured and should be re-fit if an evaluation set
# ever exists.
PROVENANCE_WEIGHT: dict[str, float] = {
    "user_stated": 1.0,
    "conversation_digest": 0.7,
    "agent_inferred": 0.5,
}
_SOURCE_TAG = {"user_stated": "said", "conversation_digest": "digest", "agent_inferred": "inferred"}


def _terms(text: str) -> list[str]:
    return [w for w in _WORD.findall((text or "").lower()) if w not in _STOP and len(w) > 1]


def _age_days(created_at: Any, now: datetime) -> Optional[float]:
    if not created_at:
        return None
    try:
        dt = created_at if isinstance(created_at, datetime) else datetime.fromisoformat(
            str(created_at).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0.0, (now - dt).total_seconds() / 86400.0)


def render_memory_line(entry: dict[str, Any]) -> str:
    """One compact line per fact: no keys, no braces, and no date. The Qwen
    tokenizer spends one token per digit, so an ISO date cost ~11 tokens of a
    ~30-token line. Order is chronological and selection already used recency,
    so the model loses nothing it was using."""
    text = " ".join(str(entry.get("text", "")).split())
    tag = _SOURCE_TAG.get(entry.get("source"), "note")
    return f"- {text} ({tag})"


def render_memory(entries: Iterable[dict[str, Any]]) -> str:
    return "\n".join(render_memory_line(e) for e in entries)


def _bm25(query_terms: list[str], docs: list[list[str]], k1: float = 1.2, b: float = 0.75) -> list[float]:
    """Okapi BM25 over the memory entries themselves. The corpus is the user's
    own <=120 entries, so IDF is computed in place -- no index, no embedding
    call, no network dependency (the embedding provider fails in practice; see
    embeddings.py)."""
    n = len(docs)
    if n == 0 or not query_terms:
        return [0.0] * n
    avgdl = (sum(len(d) for d in docs) / n) or 1.0
    df: dict[str, int] = {}
    for d in docs:
        for t in set(d):
            df[t] = df.get(t, 0) + 1
    scores = []
    for d in docs:
        tf: dict[str, int] = {}
        for t in d:
            tf[t] = tf.get(t, 0) + 1
        s = 0.0
        for t in set(query_terms):
            f = tf.get(t, 0)
            if not f:
                continue
            idf = math.log(1.0 + (n - df[t] + 0.5) / (df[t] + 0.5))
            s += idf * (f * (k1 + 1.0)) / (f + k1 * (1.0 - b + b * len(d) / avgdl))
        scores.append(s)
    return scores


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def select_memory(
    entries: list[dict[str, Any]],
    query: str,
    token_budget: int,
    *,
    now: Optional[datetime] = None,
    half_life_days: float = 30.0,
    standing_fraction: float = 0.35,
    dedupe_jaccard: float = 0.8,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Choose which memory entries enter the prompt under a token budget.

    Two channels, because relevance-only selection has a known failure: a
    standing preference ("keep answers short") shares no words with today's
    question, so a purely query-conditioned ranking drops exactly the facts that
    should shape every answer.

      standing channel   (`standing_fraction` of the budget): ranked by
                         provenance and recency only, regardless of the query.
      relevance channel  (the remainder): 0.60*BM25 + 0.25*recency + 0.15*provenance.

    Recency is exponential forgetting, 2^(-age/half_life) -- the same family as
    Ebbinghaus retention and the recency term in "Generative Agents" retrieval.
    Near-duplicates (token-set Jaccard >= `dedupe_jaccard`) are skipped, a cheap
    stand-in for MMR: conversation digests repeat each other.

    Weights are priors. No labelled data exists to fit them; the tests prove the
    mechanism (a relevant old fact beats a recent irrelevant one under a tight
    budget; a standing preference survives an unrelated query), not an optimum.

    Returns (selected entries in chronological order, report). The report is
    MK-5's "tell the caller": how many entries were considered, kept, dropped.
    """
    now = now or datetime.now(timezone.utc)
    n = len(entries)
    report: dict[str, Any] = {"considered": n, "selected": 0, "dropped": 0,
                              "tokens": 0, "budget": token_budget}
    if n == 0 or token_budget <= 0:
        report["dropped"] = n
        return [], report

    docs = [_terms(e.get("text", "")) for e in entries]
    bm = _bm25(_terms(query), docs)
    bm_max = max(bm) or 1.0
    rel = [s / bm_max for s in bm]

    rec: list[float] = []
    for e in entries:
        age = _age_days(e.get("created_at"), now)
        rec.append(0.5 ** ((half_life_days if age is None else age) / half_life_days))
    prov = [PROVENANCE_WEIGHT.get(e.get("source"), 0.5) for e in entries]
    cost = [1 + estimate_tokens(render_memory_line(e)) for e in entries]   # +1: newline separator
    sets = [set(d) for d in docs]

    chosen: list[int] = []
    used = 0

    def take(order: list[int], limit: int) -> None:
        nonlocal used
        for i in order:
            if i in chosen or used + cost[i] > limit:
                continue
            if any(_jaccard(sets[i], sets[j]) >= dedupe_jaccard for j in chosen):
                continue
            chosen.append(i)
            used += cost[i]

    standing_limit = int(token_budget * standing_fraction)
    take(sorted(range(n), key=lambda i: (-(0.5 * prov[i] + 0.5 * rec[i]), i)), standing_limit)
    take(sorted(range(n), key=lambda i: (-(0.60 * rel[i] + 0.25 * rec[i] + 0.15 * prov[i]), i)),
         token_budget)

    chosen.sort()   # chronological order reads naturally; storage order is oldest-first
    report.update(selected=len(chosen), dropped=n - len(chosen), tokens=used)
    return [entries[i] for i in chosen], report


# ─── Whole-prompt trimming ───────────────────────────────────────────────────
def _tag(content: str) -> str:
    if content.startswith("[prior_conversations digest]"):
        return "digest"
    if content.startswith("[memory_read result"):
        return "memory"
    # Prefix match, not `result]`: a stubbed result ("[x result trimmed ...]")
    # must stay a tool message, or step 2 would treat the stub as an old turn.
    if re.match(r"\[[a-z_]+ result", content):
        return "tool"
    return "turn"


def trim_messages_to_budget(
    messages: list[dict[str, Any]],
    max_tokens: int,
    *,
    fixed_tokens: int = 0,
    keep_tail: int = 4,
    pin_contents: Collection[str] = (),
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Shed context until the prompt fits, in a stated priority order, and say
    what was shed. Never touches the system message (index 0), the last
    `keep_tail` messages (the newest observations), or any message whose content
    exactly equals one of `pin_contents` -- the loop pins the user's goal, which
    is an ordinary-looking user turn that stops being near the tail from the
    second iteration on and would otherwise be dropped as "old history".

    `fixed_tokens` is what the window must also hold OUTSIDE `messages`: the
    tool definitions and the reserved output budget. The system message is in
    `messages` and is already counted there -- do not add it again.

    Shedding order, first to go -> last to go:
      1. older tool results   -> replaced by a one-line stub (structure kept)
      2. older conversation turns of this thread -> dropped, oldest first
      3. prior-conversation digest -> halved, then dropped
      4. memory block -> halved, then dropped

    Rationale for the order: a stale web_search blob is the cheapest thing to
    re-fetch; old turns of the current thread are the next most replaceable;
    the cross-thread digest and durable memory are what the founder cannot
    re-supply without repeating themselves, so they go last. This is a policy
    choice, not a derived optimum.

    Compare with the default it replaces: Ollama drops the OLDEST tokens, which
    is the digest and memory, first.
    """
    msgs = [dict(m) for m in messages]
    pins = set(pin_contents)

    def protected_set() -> set[int]:
        tail = range(max(1, len(msgs) - keep_tail), len(msgs))
        return {0} | set(tail) | {k for k, m in enumerate(msgs) if (m.get("content") or "") in pins}

    protected = protected_set()

    def total() -> int:
        return fixed_tokens + sum(message_tokens(m) for m in msgs)

    before = total()
    report: dict[str, Any] = {
        "budget": max_tokens, "tokens_before": before, "tokens_after": before,
        "tool_results_stubbed": 0, "turns_dropped": 0, "digest": "kept", "memory": "kept",
        "fits": before <= max_tokens,
    }
    if before <= max_tokens:
        return msgs, report

    # 1. older tool results -> stub
    for i, m in enumerate(msgs):
        if total() <= max_tokens:
            break
        if i in protected or _tag(m.get("content") or "") != "tool":
            continue
        name = re.match(r"\[([a-z_]+) result\]", m["content"])
        stub = f"[{name.group(1) if name else 'tool'} result trimmed to fit the context window]"
        if m["content"] != stub:
            m["content"] = stub
            report["tool_results_stubbed"] += 1

    # 2. older turns of this thread -> drop oldest first
    i = 1
    while total() > max_tokens and i < len(msgs):
        if i in protected or _tag(msgs[i].get("content") or "") != "turn":
            i += 1
            continue
        del msgs[i]
        protected = protected_set()
        report["turns_dropped"] += 1

    # 3 & 4. digest, then memory: halve, then drop
    for label in ("digest", "memory"):
        while total() > max_tokens:
            idx = next((k for k, m in enumerate(msgs)
                        if k not in protected and _tag(m.get("content") or "") == label), None)
            if idx is None:
                break
            content = msgs[idx]["content"]
            head, _, body = content.partition("\n")   # both are "[tag]:\n<body>"
            if len(body) > 160:
                cut = body[: len(body) // 2]
                cut = cut[: cut.rfind("\n")] if "\n" in cut else cut
                msgs[idx]["content"] = head + "\n" + cut
                report[label] = "trimmed"
            else:
                del msgs[idx]
                protected = protected_set()
                report[label] = "dropped"

    report["tokens_after"] = total()
    report["fits"] = report["tokens_after"] <= max_tokens
    return msgs, report
