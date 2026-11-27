"""
The brief composer, and above all the validator that stops a model from inventing facts.

The brief's two promises are "it does not lie" and "it does not fail":
  * every deterministic line is a Signal built from real rows;
  * the model may only choose and phrase actions, and anything it writes is checked against the
    signals it cites. A number, name or link that is not in them gets that action dropped;
  * if the model is absent, slow, malformed or dishonest, the deterministic brief stands.

Run:  python -m unittest tests.test_brief_compose -v
"""
from __future__ import annotations

import asyncio
import json
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

from app.services import brief_compose as bc
from app.services.brief_signals import Signal

NOW = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)   # a Friday

OVERDUE = Signal(
    id="task_overdue:t1", kind="task_overdue", score=76, severity="high", label="Pricing",
    title='Overdue: "Ship pricing page" was due 2026-11-20 (7 days ago)',
    evidence=[{"label": "task", "ref": "t1"}], next_text='Finish or re-date "Ship pricing page"', next_why="7 days overdue")
OVERDUE2 = Signal(
    id="task_overdue:t2", kind="task_overdue", score=74, severity="high",
    title='Overdue: "Call Dana" was due 2026-11-25 (2 days ago)', evidence=[{"label": "task", "ref": "t2"}],
    next_text='Finish or re-date "Call Dana"', next_why="2 days overdue")
OVERDUE3 = Signal(
    id="task_overdue:t3", kind="task_overdue", score=73, severity="high",
    title='Overdue: "File taxes" was due 2026-11-24 (3 days ago)', evidence=[{"label": "task", "ref": "t3"}],
    next_text='Finish or re-date "File taxes"', next_why="3 days overdue")
UNMERGED = Signal(
    id="repo_unmerged:foundry", kind="repo_unmerged", score=62, severity="medium", label="foundry",
    title="foundry: 4 branches not merged into main (oldest idle 56 days: stark-jobs-redesign)",
    evidence=[{"label": "branch", "ref": "stark-jobs-redesign"}],
    action={"type": "create_task", "priority": "medium", "title": "Merge or close 4 unmerged branches in foundry"},
    next_text="Merge or close 4 branches in foundry", next_why="Oldest has been idle 56 days")
PROGRESS = Signal(id="progress:tasks", kind="progress", score=30, severity="info",
                  title="Completed 3 tasks in the last 7 days (2 the week before)")
MEMORY = Signal(id="memory:abc", kind="memory", score=20, severity="info",
                title='Remembered (you said, 1 day ago): "Raising a seed round in Q1"')
ALL = [OVERDUE, OVERDUE2, OVERDUE3, UNMERGED, PROGRESS, MEMORY]
COVERAGE = {"sources": ["12 tasks"], "not_connected": ["GitHub: not connected yet"], "local_repos_enabled": True}


def fake_provider(text=None, *, raises=False, configured=True, delay=0.0):
    async def complete(messages, **kw):
        if raises:
            raise RuntimeError("model unavailable")
        if delay:
            await asyncio.sleep(delay)
        yield SimpleNamespace(is_final=True, content=text)
    return SimpleNamespace(is_configured=lambda: configured, complete=complete)


class TestDeterministic(unittest.TestCase):
    def setUp(self):
        self.b = bc.build_deterministic(ALL, now=NOW, coverage=COVERAGE)

    def test_next_actions_are_the_top_scores_with_at_most_two_per_kind(self):
        ids = [a["id"] for a in self.b["next_actions"]]
        self.assertEqual(ids, ["task_overdue:t1", "task_overdue:t2", "repo_unmerged:foundry"])   # t3 would be a third overdue
        self.assertLessEqual(len(ids), bc.MAX_NEXT)

    def test_headline_counts_what_needs_you_and_leads_with_the_top_action(self):
        self.assertEqual(self.b["headline"], '4 things need you. Start here: Finish or re-date "Ship pricing page".')

    def test_sections_split_by_meaning_and_info_is_never_in_needs(self):
        sec = {s["key"]: [i["id"] for i in s["items"]] for s in self.b["sections"]}
        self.assertEqual(sec["needs"], ["task_overdue:t1", "task_overdue:t2", "task_overdue:t3", "repo_unmerged:foundry"])
        self.assertEqual(sec["moving"], ["progress:tasks"])
        self.assertEqual(sec["remembered"], ["memory:abc"])

    def test_every_action_carries_the_signal_it_came_from(self):
        for a in self.b["next_actions"]:
            self.assertEqual(a["signal_ids"], [a["id"]])
        self.assertEqual(self.b["next_actions"][2]["action"]["type"], "create_task")
        self.assertIsNone(self.b["next_actions"][0]["action"])

    def test_it_says_it_was_not_made_by_a_model(self):
        self.assertEqual(self.b["generated_by"], "deterministic")
        self.assertEqual(self.b["date"], "2026-11-27")

    def test_one_thing_uses_the_singular(self):
        b = bc.build_deterministic([OVERDUE], now=NOW, coverage=COVERAGE)
        self.assertTrue(b["headline"].startswith("1 thing needs you."))

    def test_only_information_says_nothing_needs_you(self):
        b = bc.build_deterministic([PROGRESS, MEMORY], now=NOW, coverage=COVERAGE)
        self.assertTrue(b["headline"].startswith("Nothing needs you right now."))
        self.assertEqual(b["next_actions"], [])
        self.assertEqual(b["setup"], [])

    def test_cold_start_is_a_setup_checklist_not_an_empty_page(self):
        b = bc.build_deterministic([], now=NOW, coverage=COVERAGE)
        self.assertIn("I don't know your work yet", b["headline"])
        self.assertEqual(len(b["setup"]), 3)
        self.assertTrue(any("repo" in s["text"] for s in b["setup"]))
        b2 = bc.build_deterministic([], now=NOW, coverage={**COVERAGE, "local_repos_enabled": False})
        self.assertEqual(len(b2["setup"]), 2)                       # no repo suggestion where repos are unavailable

    def test_coverage_is_passed_through_so_the_page_can_say_what_it_did_not_read(self):
        self.assertEqual(self.b["coverage"]["not_connected"], ["GitHub: not connected yet"])

    def test_needs_is_capped(self):
        many = [Signal(id=f"x:{i}", kind=f"k{i}", score=60 - i, severity="medium", title=f"t{i}",
                       next_text=f"do {i}") for i in range(20)]
        b = bc.build_deterministic(many, now=NOW, coverage=COVERAGE)
        self.assertEqual(len(b["sections"][0]["items"]), bc.MAX_NEEDS)

    def test_speech_is_short_sentences_with_the_weekday(self):
        s = bc.render_speech(self.b)
        self.assertTrue(s.startswith("Here's your brief for Friday."))
        self.assertIn("First: Finish or re-date \"Ship pricing page\". 7 days overdue.", s)
        self.assertNotIn("task_overdue", s)
        self.assertNotIn("{", s)


GOOD = {"headline": "Two overdue items, then the stale branches.",
        "actions": [{"ids": ["task_overdue:t1"], "text": 'Finish "Ship pricing page" today', "why": "It is 7 days overdue"},
                    {"ids": ["repo_unmerged:foundry"], "text": "Merge or close the 4 stale branches in foundry", "why": "Oldest idle 56 days"}]}


def check(obj, shown=ALL):
    return bc.validate_llm(obj if isinstance(obj, str) else json.dumps(obj), shown)


class TestValidatorAcceptsHonestOutput(unittest.TestCase):
    def test_grounded_output_is_accepted_in_full(self):
        v = check(GOOD)
        self.assertEqual([a["id"] for a in v["actions"]], ["task_overdue:t1", "repo_unmerged:foundry"])
        self.assertEqual(v["headline"], GOOD["headline"])

    def test_the_action_payload_comes_from_the_cited_signal_not_the_model(self):
        v = check(GOOD)
        self.assertIsNone(v["actions"][0]["action"])
        self.assertEqual(v["actions"][1]["action"]["title"], "Merge or close 4 unmerged branches in foundry")

    def test_json_wrapped_in_prose_or_a_fence_is_still_read(self):
        wrapped = "Sure! Here you go:\n```json\n" + json.dumps(GOOD) + "\n```\nHope that helps."
        self.assertEqual(len(check(wrapped)["actions"]), 2)

    def test_signal_ids_key_is_accepted_as_an_alias(self):
        g = {"actions": [{"signal_ids": ["task_overdue:t1"], "text": 'Finish "Ship pricing page"', "why": ""}]}
        self.assertEqual(len(check(g)["actions"]), 1)

    def test_a_count_in_the_headline_is_allowed_up_to_the_number_of_facts(self):
        g = dict(GOOD, headline="6 things need you, start with pricing.")
        self.assertEqual(check(g)["headline"], g["headline"])


class TestValidatorRejectsInvention(unittest.TestCase):
    """Each of these is a lie a small model plausibly tells. Each must not reach the founder."""

    def one(self, text, why="", ids=("task_overdue:t1",)):
        return check({"actions": [{"ids": list(ids), "text": text, "why": why}]})

    def test_an_invented_date_is_rejected(self):
        self.assertIsNone(self.one("Finish pricing before 2026-12-01"))

    def test_an_invented_number_is_rejected(self):
        self.assertIsNone(self.one('Finish "Ship pricing page" within 3 hours'))
        self.assertIsNone(self.one("Finish it", why="It is 9 days overdue"))        # the true figure is 7

    def test_a_number_borrowed_from_a_different_signal_is_rejected(self):
        # "56" is a real fact, but about the branches, not about the task being cited.
        self.assertIsNone(self.one('Finish "Ship pricing page"', why="Idle 56 days"))

    def test_an_invented_name_is_rejected(self):
        self.assertIsNone(self.one("Ask Priya to finish the pricing page"))
        self.assertIsNone(self.one("Send the pricing page to Acme"))

    def test_a_name_that_is_in_the_cited_signal_is_allowed(self):
        v = self.one("Finish the Pricing work", ids=("task_overdue:t1",))
        self.assertIsNotNone(v)                                                   # "Pricing" is the signal's label

    def test_a_link_is_rejected(self):
        self.assertIsNone(self.one("Finish it, see https://example.test/pricing"))
        self.assertIsNone(self.one("Finish it", why="docs at www.example.test"))

    def test_an_unknown_signal_id_is_rejected(self):
        self.assertIsNone(check({"actions": [{"ids": ["task_overdue:t999"], "text": "Do a thing", "why": ""}]}))
        self.assertIsNone(check({"actions": [{"ids": ["task_overdue:t1", "made:up"], "text": "Do a thing", "why": ""}]}))

    def test_missing_or_empty_ids_are_rejected(self):
        self.assertIsNone(check({"actions": [{"ids": [], "text": "Do a thing", "why": ""}]}))
        self.assertIsNone(check({"actions": [{"text": "Do a thing", "why": ""}]}))

    def test_overlong_text_is_rejected(self):
        self.assertIsNone(self.one("Finish " + "very " * 60 + "soon"))

    def test_a_dishonest_action_is_dropped_but_an_honest_one_survives(self):
        g = {"actions": [{"ids": ["task_overdue:t1"], "text": "Finish pricing by 2026-12-30", "why": ""},
                         {"ids": ["task_overdue:t2"], "text": 'Finish "Call Dana" today', "why": "2 days overdue"}]}
        v = check(g)
        self.assertEqual([a["id"] for a in v["actions"]], ["task_overdue:t2"])

    def test_an_invented_headline_is_dropped_but_honest_actions_are_kept(self):
        g = dict(GOOD, headline="You have 40 overdue tasks across 9 ventures.")
        v = check(g)
        self.assertIsNone(v["headline"])
        self.assertEqual(len(v["actions"]), 2)

    def test_only_three_actions_are_ever_considered(self):
        many = {"actions": [{"ids": ["task_overdue:t1"], "text": 'Finish "Ship pricing page"', "why": ""}] * 6}
        self.assertEqual(len(check(many)["actions"]), 3)

    def test_garbage_is_none(self):
        for raw in ("", "no json at all", "{broken", "[1,2,3]", '{"actions": "nope"}', '{"actions": []}', "null"):
            self.assertIsNone(check(raw), raw)

    def test_non_dict_actions_are_ignored(self):
        self.assertIsNone(check({"actions": ["do the thing", 5, None]}))


class TestPolishFallsBackEveryWhichWay(unittest.TestCase):
    def run_polish(self, provider):
        base = bc.build_deterministic(ALL, now=NOW, coverage=COVERAGE)
        snapshot = json.dumps(base, sort_keys=True)
        out = asyncio.run(bc.polish_with_llm(base, ALL, provider))
        self.assertEqual(json.dumps(base, sort_keys=True), snapshot, "the input brief must never be mutated")
        return base, out

    def test_a_good_model_rephrases_the_actions_and_nothing_else_not_even_the_headline(self):
        base, out = self.run_polish(fake_provider(json.dumps(GOOD)))
        self.assertEqual(out["generated_by"], "llm")
        self.assertEqual(out["headline"], base["headline"])      # measured worse than the rule-based one
        self.assertEqual([a["id"] for a in out["next_actions"]][:2], ["task_overdue:t1", "repo_unmerged:foundry"])  # model's two
        self.assertEqual(len(out["next_actions"]), 3)                # a third is backfilled from the rules
        self.assertEqual(out["sections"], base["sections"])         # the facts are untouched
        self.assertEqual(out["coverage"], base["coverage"])

    def test_the_model_pass_never_leaves_the_founder_with_fewer_actions_than_the_rules(self):
        one = json.dumps({"actions": [{"ids": ["task_overdue:t2"], "text": 'Finish "Call Dana" today', "why": "2 days overdue"}]})
        base, out = self.run_polish(fake_provider(one))
        self.assertEqual(len(base["next_actions"]), 3)
        self.assertEqual(len(out["next_actions"]), 3)                               # backfilled, not shortened
        ids = [a["id"] for a in out["next_actions"]]
        self.assertEqual(ids[0], "task_overdue:t2")                                 # the model's choice leads
        self.assertEqual(len(set(ids)), 3)                                          # and nothing is duplicated
        self.assertEqual(out["next_actions"][0]["text"], 'Finish "Call Dana" today')

    def test_every_failure_mode_returns_none_so_the_deterministic_brief_stands(self):
        cases = {
            "raises": fake_provider(raises=True),
            "not configured": fake_provider(json.dumps(GOOD), configured=False),
            "no provider": None,
            "empty reply": fake_provider(""),
            "not json": fake_provider("I'm sorry, I can't do that."),
            "all lies": fake_provider(json.dumps({"actions": [{"ids": ["task_overdue:t1"], "text": "Done by 2027-01-01", "why": ""}]})),
        }
        for name, prov in cases.items():
            with self.subTest(name):
                _, out = self.run_polish(prov)
                self.assertIsNone(out)

    def test_a_slow_model_times_out_instead_of_hanging_the_page(self):
        with mock.patch.object(bc, "LLM_TIMEOUT_S", 0.05), mock.patch.object(bc, "LLM_GRACE_S", 0.05):
            _, out = self.run_polish(fake_provider(json.dumps(GOOD), delay=1.0))
        self.assertIsNone(out)

    def test_nothing_to_phrase_means_no_model_call(self):
        called = []
        prov = fake_provider(json.dumps(GOOD))
        prov.complete = lambda *a, **k: called.append(1)
        self.assertIsNone(asyncio.run(bc.polish_with_llm({"x": 1}, [PROGRESS, MEMORY], prov)))
        self.assertEqual(called, [])

    def test_the_model_is_not_even_asked_for_a_headline(self):
        self.assertNotIn("headline", bc.llm_messages([OVERDUE])[1]["content"])

    def test_the_model_is_only_shown_the_facts_and_told_not_to_invent(self):
        msgs = bc.llm_messages([OVERDUE, UNMERGED])
        self.assertIn("ONLY the facts", msgs[0]["content"])
        self.assertIn("task_overdue:t1", msgs[1]["content"])
        self.assertNotIn("Remembered", msgs[1]["content"])


if __name__ == "__main__":
    unittest.main()
