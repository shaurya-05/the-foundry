"""
Signal rules for the daily brief, each against a known answer: a fact it must produce and the
near-misses it must not. Pure: no database, no model, no git.

Run:  python -m unittest tests.test_brief_signals -v
"""
from __future__ import annotations

import unittest
from datetime import date, datetime, timedelta, timezone

from app.services import brief_signals as bs

NOW = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)


def days_ago(n: float) -> datetime:
    return NOW - timedelta(days=n)


def task(i, status="todo", due=None, updated=0, project=None, priority="medium", title=None):
    return {"id": f"t{i}", "title": title or f"Task {i}", "status": status, "priority": priority,
            "project_id": project, "due_date": due, "created_at": days_ago(updated + 1), "updated_at": days_ago(updated)}


class TestNormalisation(unittest.TestCase):
    def test_to_dt_handles_every_shape_the_two_databases_return(self):
        self.assertEqual(bs.to_dt("2026-11-20"), datetime(2026, 11, 20, tzinfo=timezone.utc))
        self.assertEqual(bs.to_dt("2026-11-20 08:30:00"), datetime(2026, 11, 20, 8, 30, tzinfo=timezone.utc))   # SQLite, naive
        self.assertEqual(bs.to_dt(date(2026, 11, 20)), datetime(2026, 11, 20, tzinfo=timezone.utc))              # asyncpg DATE
        self.assertEqual(bs.to_dt("2026-11-20T08:30:00Z"), datetime(2026, 11, 20, 8, 30, tzinfo=timezone.utc))
        est = datetime(2026, 11, 20, 3, 0, tzinfo=timezone(timedelta(hours=-5)))
        self.assertEqual(bs.to_dt(est), datetime(2026, 11, 20, 8, 0, tzinfo=timezone.utc))
        self.assertIsNone(bs.to_dt(None))
        self.assertIsNone(bs.to_dt(""))
        self.assertIsNone(bs.to_dt("not a date"))

    def test_plural_and_ago(self):
        self.assertEqual(bs.plural(1, "day"), "1 day")
        self.assertEqual(bs.plural(2, "day"), "2 days")
        self.assertEqual(bs.plural(2, "branch", "branches"), "2 branches")
        self.assertEqual((bs.ago(0), bs.ago(1), bs.ago(5)), ("today", "1 day ago", "5 days ago"))


class TestOverdueAndBlocked(unittest.TestCase):
    def setUp(self):
        self.tasks = [
            task(1, due="2026-11-20"),                                       # 7 days overdue
            task(2, status="in_progress", due="2026-11-26", priority="high"),  # 1 day overdue, high priority
            task(3, status="completed", due="2026-11-01"),                   # done: never overdue
            task(4, status="blocked", due="2026-11-01"),                     # blocked has its own signal
            task(5, due="2026-11-28"),                                       # due tomorrow: not overdue
            task(6, due=None),                                               # no date: not overdue
        ]
        self.sigs = bs.signals_from_tasks(self.tasks, {}, NOW)

    def test_only_genuinely_overdue_open_tasks(self):
        ids = {s.id for s in self.sigs if s.kind == "task_overdue"}
        self.assertEqual(ids, {"task_overdue:t1", "task_overdue:t2"})

    def test_overdue_is_ordered_by_due_date_and_counts_days_exactly(self):
        overdue = [s for s in self.sigs if s.kind == "task_overdue"]
        self.assertEqual(overdue[0].id, "task_overdue:t1")
        self.assertIn("(7 days ago)", overdue[0].title)
        self.assertIn("(1 day ago)", overdue[1].title)             # singular
        self.assertTrue(all(s.severity == "high" for s in overdue))

    def test_score_rises_with_age_and_priority(self):
        by = {s.id: s.score for s in self.sigs}
        self.assertAlmostEqual(by["task_overdue:t1"], 70 + 7 * 0.8)
        self.assertAlmostEqual(by["task_overdue:t2"], 70 + 1 * 0.8 + 5)

    def test_blocked_is_its_own_signal_not_double_counted_as_overdue(self):
        blocked = [s for s in self.sigs if s.kind == "task_blocked"]
        self.assertEqual([s.id for s in blocked], ["task_blocked:t4"])
        self.assertNotIn("task_overdue:t4", {s.id for s in self.sigs})

    def test_overdue_is_capped_at_five(self):
        many = [task(i, due="2026-11-01") for i in range(20)]
        self.assertEqual(len([s for s in bs.signals_from_tasks(many, {}, NOW) if s.kind == "task_overdue"]), 5)


class TestIdleTasksAreGrouped(unittest.TestCase):
    def test_grouped_per_project_and_counted_exactly(self):
        tasks = ([task(i, project="p1", updated=20) for i in range(12)] +        # 12 idle in p1
                 [task(100 + i, project="p1", updated=3) for i in range(3)] +    # recent: not idle
                 [task(200 + i, project=None, updated=40) for i in range(4)])    # 4 idle, no project
        sigs = {s.id: s for s in bs.signals_from_tasks(tasks, {"p1": "Pricing"}, NOW) if s.kind == "task_stale"}
        self.assertEqual(set(sigs), {"task_stale:p1", "task_stale:none"})
        self.assertIn("12 tasks in Pricing haven't moved in 14+ days (oldest: 20 days)", sigs["task_stale:p1"].title)
        self.assertIn("4 tasks with no project haven't moved in 14+ days (oldest: 40 days)", sigs["task_stale:none"].title)
        self.assertEqual((sigs["task_stale:p1"].severity, sigs["task_stale:none"].severity), ("medium", "low"))

    def test_one_task_uses_the_singular(self):
        s = bs.signals_from_tasks([task(1, project="p", updated=30)], {"p": "Alpha"}, NOW)
        self.assertIn("1 task in Alpha hasn't moved", [x.title for x in s if x.kind == "task_stale"][0])

    def test_a_huge_pile_never_outranks_a_real_deadline(self):
        tasks = [task(i, updated=90) for i in range(500)] + [task(9999, due="2026-11-26")]
        sigs = bs.signals_from_tasks(tasks, {}, NOW)
        stale = max(s.score for s in sigs if s.kind == "task_stale")
        overdue = max(s.score for s in sigs if s.kind == "task_overdue")
        self.assertLessEqual(stale, 60)
        self.assertGreater(overdue, stale)

    def test_overdue_and_blocked_tasks_are_not_also_counted_as_idle(self):
        tasks = [task(1, due="2026-11-01", updated=40), task(2, status="blocked", updated=40), task(3, updated=40)]
        stale = [s for s in bs.signals_from_tasks(tasks, {}, NOW) if s.kind == "task_stale"]
        self.assertEqual(len(stale), 1)
        self.assertTrue(stale[0].title.startswith("1 task "))

    def test_stale_suggests_a_real_task(self):
        s = [x for x in bs.signals_from_tasks([task(1, updated=30)], {}, NOW) if x.kind == "task_stale"][0]
        self.assertEqual(s.action["type"], "create_task")
        self.assertIn("Triage", s.action["title"])


class TestProgress(unittest.TestCase):
    def test_momentum_counts_this_week_and_the_week_before(self):
        tasks = ([task(i, status="completed", updated=2) for i in range(3)] +
                 [task(10 + i, status="completed", updated=10) for i in range(2)])
        p = [s for s in bs.signals_from_tasks(tasks, {}, NOW) if s.kind == "progress"]
        self.assertEqual(p[0].title, "Completed 3 tasks in the last 7 days (2 the week before)")
        self.assertEqual(p[0].severity, "info")

    def test_nothing_finishing_is_called_out_only_with_enough_open_work(self):
        many = [task(i, updated=1) for i in range(12)]
        few = [task(i, updated=1) for i in range(9)]
        self.assertTrue([s for s in bs.signals_from_tasks(many, {}, NOW) if s.kind == "no_progress"])
        self.assertFalse([s for s in bs.signals_from_tasks(few, {}, NOW) if s.kind == "no_progress"])

    def test_legacy_done_counts_as_completed(self):
        p = [s for s in bs.signals_from_tasks([task(1, status="done", updated=1)], {}, NOW) if s.kind == "progress"]
        self.assertEqual(len(p), 1)


class TestOtherSources(unittest.TestCase):
    def test_empty_active_project_only(self):
        projects = [{"id": "a", "title": "Has tasks", "status": "active"}, {"id": "b", "title": "Empty", "status": "active"},
                    {"id": "c", "title": "Paused empty", "status": "paused"}]
        s = bs.signals_from_projects(projects, [{"project_id": "a"}])
        self.assertEqual([x.id for x in s], ["project_empty:b"])

    def test_watch_notice_only_when_there_is_one(self):
        w = [{"id": "w1", "query": "competitor pricing", "pending_notice": "  Acme cut prices 20%  "},
             {"id": "w2", "query": "quiet", "pending_notice": None}, {"id": "w3", "query": "blank", "pending_notice": "  "}]
        s = bs.signals_from_watches(w)
        self.assertEqual([x.id for x in s], ["watch_notice:w1"])
        self.assertEqual(s[0].title, 'Watch "competitor pricing": Acme cut prices 20%')

    def test_activity_gap_boundaries(self):
        self.assertEqual(bs.signal_from_activity(None, NOW), [])
        self.assertEqual(bs.signal_from_activity(days_ago(6), NOW), [])
        g = bs.signal_from_activity(days_ago(56), NOW)
        self.assertEqual(len(g), 1)
        self.assertIn("56 days (last: 2026-10-02)", g[0].title)
        self.assertLessEqual(g[0].score, 75)

    def test_memory_recent_only_newest_three_with_provenance(self):
        e = [{"text": "old fact", "source": "user_stated", "created_at": days_ago(30).isoformat()},
             {"text": "a", "source": "user_stated", "created_at": days_ago(1).isoformat()},
             {"text": "b", "source": "agent_inferred", "created_at": days_ago(2).isoformat()},
             {"text": "c", "source": "conversation_digest", "created_at": days_ago(3).isoformat()},
             {"text": "d", "source": "user_stated", "created_at": days_ago(4).isoformat()}]
        s = bs.signals_from_memory(e, NOW)
        self.assertEqual(len(s), 3)
        self.assertNotIn("old fact", " ".join(x.title for x in s))
        self.assertIn("you said, 1 day ago", s[0].title)
        self.assertIn("I inferred", s[1].title)
        self.assertTrue(all(x.severity == "info" for x in s))

    def test_memory_ids_are_stable(self):
        e = [{"text": "same text", "source": "user_stated", "created_at": days_ago(1).isoformat()}]
        self.assertEqual(bs.signals_from_memory(e, NOW)[0].id, bs.signals_from_memory(e, NOW)[0].id)


class TestSignalContract(unittest.TestCase):
    def test_numbers_are_the_digits_a_model_is_allowed_to_repeat(self):
        s = bs.signals_from_tasks([task(1, due="2026-11-20", title="Ship v2")], {}, NOW)[0]
        for n in ("2026", "11", "20", "7", "2"):
            self.assertIn(n, s.numbers())

    def test_every_signal_has_a_stable_id_and_a_known_severity(self):
        tasks = [task(1, due="2026-11-20"), task(2, status="blocked"), task(3, updated=30)]
        for s in bs.signals_from_tasks(tasks, {}, NOW):
            self.assertTrue(s.id and ":" in s.id or s.id.startswith(("progress", "no_progress")))
            self.assertIn(s.severity, ("high", "medium", "low", "info"))


class TestReceiptsSayWhatTheyAre(unittest.TestCase):
    """The pitch is 'every line opens to its receipt'. A receipt that reads `task: 59f4a9fa` proves
    nothing to a person, so every evidence item from the workspace rules must carry a human title
    and the facts, and the stable id must stay in `ref` (the grounding validator reads it)."""

    def _all_evidence(self):
        projects = {"p1": "Hearth"}
        tasks = [task(1, due="2026-11-20", project="p1", title="Ship the page"),
                 task(2, status="blocked", project="p1", title="Go live"),
                 task(3, updated=30, project="p1", title="Old thing")]
        sigs = bs.signals_from_tasks(tasks, projects, NOW)
        sigs += bs.signals_from_projects([{"id": "p9", "title": "Investor update", "status": "active"}], [])
        sigs += bs.signals_from_watches([{"id": "w1", "query": "competitor pricing", "pending_notice": "FreshBooks added a plan at $19"}])
        sigs += bs.signals_from_memory([{"text": "Prefers Friday deploys", "source": "user_stated", "created_at": days_ago(2)}], NOW)
        return sigs

    def test_every_workspace_receipt_has_a_title_and_facts(self):
        sigs = self._all_evidence()
        self.assertGreaterEqual(len(sigs), 5)
        for s in sigs:
            if s.kind in ("progress", "no_progress", "activity_gap"):
                continue                       # aggregate counts: the ref is the fact
            for e in s.evidence:
                self.assertTrue(e.get("title"), f"{s.kind}: receipt has no title: {e}")
                self.assertTrue(e.get("detail"), f"{s.kind}: receipt has no facts: {e}")
                self.assertTrue(e.get("ref"), f"{s.kind}: receipt lost its stable id")

    def test_the_overdue_receipt_names_the_task_the_date_and_the_project(self):
        s = next(x for x in self._all_evidence() if x.kind == "task_overdue")
        e = s.evidence[0]
        self.assertEqual(e["title"], "Ship the page")
        self.assertIn("2026-11-20", e["detail"])
        self.assertIn("Hearth", e["detail"])
        self.assertEqual(e["ref"], "t1")

    def test_receipt_text_cannot_widen_what_a_model_may_cite(self):
        """The validator grounds numbers in ref/label only. The display text must not leak into it."""
        s = bs.Signal(id="x:1", kind="task_overdue", score=70, severity="high", title="Overdue: a task",
                      evidence=[bs.ev("task", "t1", "A task", "a figure only the display text holds: 777")])
        self.assertNotIn("777", s.numbers())
        self.assertIn("777", s.evidence[0]["detail"])


if __name__ == "__main__":
    unittest.main()
