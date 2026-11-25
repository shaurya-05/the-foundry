"""
Unit tests for app.services.context_budget (contract MK-5).

Run:  python -m unittest tests.test_context_budget -v
No DB / Ollama required.
"""
from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone

from app.services.context_budget import (
    estimate_tokens,
    message_tokens,
    render_memory,
    select_memory,
    trim_messages_to_budget,
)

NOW = datetime(2026, 11, 25, tzinfo=timezone.utc)


def entry(text: str, days_old: float = 1.0, source: str = "user_stated") -> dict:
    return {"text": text, "source": source,
            "created_at": (NOW - timedelta(days=days_old)).isoformat()}


# Fixture strings with token counts MEASURED on the qwen2.5 tokenizer through Ollama's
# reported prompt_tokens (qwen2.5:3b-instruct, 2026-11-25). None of these were in the
# corpus the estimator was fitted on, so they are held-out. Re-measure with
# scripts/measure_context_window.py --calibrate if the planner model family changes.
HELD_OUT = [
    ("prose", "The founder prefers concise answers and wants the onboarding funnel reviewed before the seed round. " * 6, 103),
    ("timestamps", "2026-09-01T10:20:30.123456+00:00 " * 25, 825),
    ("json_memory", json.dumps([{"text": f"fact number {i}", "source": "user_stated",
                                 "created_at": "2026-09-01T10:20:30+00:00"} for i in range(12)]), 580),
    ("code", "def f(x):\n    return {'a': [i * 2 for i in range(x)]}\n" * 12, 252),
    ("urls", "https://api.found3ry.com/api/knowledge/search?q=x&limit=10 " * 10, 191),
    ("cjk", "创始人更喜欢简短的回答，并希望在种子轮之前审查入职漏斗。" * 8, 136),
    ("numbers", " ".join(str(10000 + i * 37) for i in range(120)), 719),
]


class TestEstimator(unittest.TestCase):
    def test_empty_is_zero(self):
        self.assertEqual(estimate_tokens(""), 0)

    def test_never_undercounts_held_out_text(self):
        # An undercount lets the budget overflow the window, which is the failure this
        # module exists to prevent. The first (per-kind ratio) estimator undercounted
        # digit-heavy text by up to 4x and would have failed here.
        for name, text, true in HELD_OUT:
            self.assertGreaterEqual(estimate_tokens(text), true, f"{name}: undercounted")

    def test_is_not_wildly_pessimistic(self):
        # An overcount wastes window: the first estimator priced the tool schemas at
        # 1.9x and the budgeter shed memory the window could easily hold.
        for name, text, true in HELD_OUT:
            self.assertLessEqual(estimate_tokens(text), true * 2.0, f"{name}: overcounted")

    def test_digits_cost_far_more_per_char_than_prose(self):
        # Qwen tokenizes every digit separately.
        digits = "1234567890" * 50
        prose = "the quick brown fox jumps over " * 16
        self.assertGreater(estimate_tokens(digits) / len(digits), 2.5 * estimate_tokens(prose) / len(prose))

    def test_compact_memory_is_much_cheaper_than_json_blob(self):
        entries = [entry(f"The user prefers option number {i} for the launch plan", days_old=i)
                   for i in range(40)]
        compact = estimate_tokens(render_memory(entries))
        blob = estimate_tokens(json.dumps(entries))
        self.assertLess(compact * 2, blob, f"compact={compact} json={blob}")


class TestSelectMemory(unittest.TestCase):
    def test_empty_and_zero_budget(self):
        sel, rep = select_memory([], "q", 100, now=NOW)
        self.assertEqual((sel, rep["dropped"]), ([], 0))
        sel, rep = select_memory([entry("a fact")], "q", 0, now=NOW)
        self.assertEqual((sel, rep["dropped"]), ([], 1))

    def test_never_exceeds_budget_and_reports_drops(self):
        entries = [entry(f"fact number {i} about topic {i % 7}", days_old=i) for i in range(120)]
        for budget in (40, 120, 400):
            sel, rep = select_memory(entries, "topic 3", budget, now=NOW)
            self.assertLessEqual(rep["tokens"], budget)
            self.assertEqual(rep["selected"], len(sel))
            self.assertEqual(rep["selected"] + rep["dropped"], rep["considered"])

    def test_relevant_old_fact_beats_irrelevant_recent_ones(self):
        entries = [entry("The seed round term sheet is due with Acme Capital", days_old=90)]
        entries += [entry(f"Likes the colour shade number {i}", days_old=1) for i in range(30)]
        sel, _ = select_memory(entries, "what is the status of the seed round term sheet", 60, now=NOW)
        self.assertIn("seed round", " ".join(e["text"] for e in sel))

    def test_standing_preference_survives_an_unrelated_query(self):
        pref = entry("Keep every answer under three sentences", days_old=5)
        noise = [entry(f"Meeting note {i} about vendor {i} pricing", days_old=0.5,
                       source="conversation_digest") for i in range(40)]
        sel, _ = select_memory([pref] + noise, "pricing for vendor 12", 90, now=NOW)
        self.assertIn(pref, sel, "a standing preference must not be dropped for sharing no words with the query")

    def test_near_duplicates_are_collapsed(self):
        dup = [entry("Launching the desktop app on macOS first", days_old=i, source="conversation_digest")
               for i in range(6)]
        sel, _ = select_memory(dup, "desktop app launch", 500, now=NOW)
        self.assertEqual(len(sel), 1)

    def test_output_is_chronological(self):
        entries = [entry(f"alpha fact {i}", days_old=100 - i) for i in range(10)]
        sel, _ = select_memory(entries, "alpha", 500, now=NOW)
        self.assertEqual(sel, sorted(sel, key=lambda e: e["created_at"]))

    def test_deterministic(self):
        entries = [entry(f"fact {i} on topic {i % 5}", days_old=i) for i in range(60)]
        a = select_memory(entries, "topic 2", 100, now=NOW)
        b = select_memory(entries, "topic 2", 100, now=NOW)
        self.assertEqual(a, b)

    def test_newest_entries_are_not_the_ones_cut(self):
        # Regression for the old loop: json.dumps(entries)[:3500] sliced the END of a
        # chronologically ordered list, so the NEWEST entries were the ones lost.
        entries = [entry(f"entry {i:03d} about the roadmap", days_old=60 - i) for i in range(60)]
        sel, _ = select_memory(entries, "roadmap", 80, now=NOW)
        self.assertIn(entries[-1], sel)

    def test_unparseable_timestamp_does_not_crash(self):
        sel, _ = select_memory([{"text": "no date here", "source": "user_stated"},
                                {"text": "bad date", "source": "user_stated", "created_at": "soon"}],
                               "date", 100, now=NOW)
        self.assertEqual(len(sel), 2)


GOAL = "THE GOAL: what should we prioritise this week?"


def loop_messages(history_turns=8, digest_lines=60, mem_lines=60, tool_chars=1500):
    """Mirror agent_loop's real order: system, digest, history, goal, memory,
    then iteration output (an old tool result, an assistant step, a newer tool result)."""
    out = [{"role": "system", "content": "SYSTEM " * 20},
           {"role": "user", "content": "[prior_conversations digest]:\n" + "digest line about the roadmap\n" * digest_lines}]
    for i in range(history_turns):
        out.append({"role": "user" if i % 2 == 0 else "assistant", "content": f"turn {i} " + "word " * 40})
    out.append({"role": "user", "content": GOAL})
    out.append({"role": "user", "content": "[memory_read result, consulted before you started]:\n" + "- a remembered fact (said)\n" * mem_lines})
    out.append({"role": "user", "content": "[web_search result]: " + json.dumps({"r": "x" * tool_chars})})   # old
    out.append({"role": "assistant", "content": "one more search"})
    out.append({"role": "user", "content": "[web_search result]: " + json.dumps({"r": "newest"})})          # newest
    return out


def toks(msgs_, tag_prefix=None):
    return sum(message_tokens(m) for m in msgs_ if tag_prefix is None or (m["content"] or "").startswith(tag_prefix))


class TestTrim(unittest.TestCase):
    def test_fits_means_untouched(self):
        m = loop_messages()
        out, rep = trim_messages_to_budget(m, 100_000)
        self.assertEqual(out, m)
        self.assertTrue(rep["fits"])

    def test_system_tail_and_goal_are_never_touched(self):
        m = loop_messages()
        for budget in (400, 150, 5):
            out, _ = trim_messages_to_budget(m, budget, keep_tail=2, pin_contents={GOAL})
            self.assertEqual(out[0], m[0])
            self.assertEqual(out[-2:], m[-2:])
            self.assertIn(GOAL, [x["content"] for x in out], f"goal was dropped at budget {budget}")

    def test_goal_is_dropped_without_pinning_which_is_why_pinning_exists(self):
        # Documents the hole: from iteration 2 the goal is an old-looking user turn.
        m = loop_messages()
        out, _ = trim_messages_to_budget(m, 120, keep_tail=2)
        self.assertNotIn(GOAL, [x["content"] for x in out])

    def test_shedding_order(self):
        m = loop_messages()
        full = toks(m)
        old_tool = toks([m[-3]])
        stub = 5 + 12
        digest, memory = toks(m, "[prior_conv"), toks(m, "[memory_read")
        turns = sum(message_tokens(x) for x in m[2:2 + 8])
        pin = {GOAL}

        # barely over -> only the stale tool result is touched
        _, r1 = trim_messages_to_budget(m, full - (old_tool - stub) // 2, keep_tail=2, pin_contents=pin)
        self.assertEqual(r1["tool_results_stubbed"], 1)
        self.assertEqual((r1["turns_dropped"], r1["digest"], r1["memory"]), (0, "kept", "kept"))

        # tool result gone AND some history must go -> turns shed before digest/memory
        t1 = full - (old_tool - stub)
        _, r2 = trim_messages_to_budget(m, t1 - turns // 2, keep_tail=2, pin_contents=pin)
        self.assertGreater(r2["turns_dropped"], 0)
        self.assertEqual((r2["digest"], r2["memory"]), ("kept", "kept"))

        # all history gone, still over -> digest is reduced, memory is not
        _, r3 = trim_messages_to_budget(m, t1 - turns - digest // 2, keep_tail=2, pin_contents=pin)
        self.assertEqual(r3["turns_dropped"], 8)
        self.assertNotEqual(r3["digest"], "kept")
        self.assertEqual(r3["memory"], "kept")

        # tighter -> memory is the last thing to be reduced
        _, r4 = trim_messages_to_budget(m, t1 - turns - digest - memory // 2, keep_tail=2, pin_contents=pin)
        self.assertEqual(r4["digest"], "dropped")
        self.assertNotEqual(r4["memory"], "kept")
        self.assertTrue(r4["fits"])

    def test_digest_and_memory_outlive_old_turns(self):
        # The measured server-side failure: Ollama drops the digest first. Here old turns go first.
        m = loop_messages(history_turns=14)
        out, rep = trim_messages_to_budget(m, int(toks(m) * 0.6), keep_tail=2, pin_contents={GOAL})
        joined = " ".join(x["content"] for x in out)
        self.assertIn("[prior_conversations digest]", joined)
        self.assertIn("[memory_read result", joined)
        self.assertGreater(rep["turns_dropped"], 0)
        self.assertTrue(rep["fits"])

    def test_impossible_budget_reports_not_fits_and_keeps_protected(self):
        m = loop_messages()
        out, rep = trim_messages_to_budget(m, 5, keep_tail=2, pin_contents={GOAL})
        self.assertFalse(rep["fits"])
        self.assertEqual(out[0], m[0])
        self.assertEqual(out[-2:], m[-2:])

    def test_report_is_consistent(self):
        m = loop_messages()
        _, rep = trim_messages_to_budget(m, 300, keep_tail=2, pin_contents={GOAL})
        self.assertLessEqual(rep["tokens_after"], rep["tokens_before"])
        self.assertEqual(rep["fits"], rep["tokens_after"] <= rep["budget"])

    def test_input_is_not_mutated(self):
        m = loop_messages()
        snapshot = json.dumps(m)
        trim_messages_to_budget(m, 200, keep_tail=2, pin_contents={GOAL})
        self.assertEqual(json.dumps(m), snapshot)


if __name__ == "__main__":
    unittest.main()
