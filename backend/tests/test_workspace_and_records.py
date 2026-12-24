"""Workspace grounding, tool selection, signed job records and the MCP server's protocol surface."""
import asyncio
import copy
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

from app.services import job_record
from app.services import workspace_tool as ws
from app.services.agent_tool_routing import (claims_a_change, is_plain_question, is_task_request, is_records_question,
                                             select_tool_definitions)

TODAY = date(2026, 3, 10)


def _task(n, title, status="todo", project="p1", due=None, priority="medium"):
    return {"id": str(n), "title": title, "status": status, "project_id": project, "due_date": due,
            "priority": priority, "updated_at": datetime.now(timezone.utc) - timedelta(days=4)}


SNAP = {
    "ventures": [{"name": "Lumen", "description": "Invoicing"}],
    "projects": [{"id": "p1", "title": "Pricing", "status": "active"}, {"id": "p2", "title": "Empty", "status": "active"}],
    "tasks": [_task(1, "Ship pricing page", "in_progress", due="2026-03-03"),
              _task(2, "Go live on billing", "blocked"),
              _task(3, "Send supplier order", due="2026-03-12", priority="high"),
              _task(4, "Publish case study", "completed")],
    "watches": [{"query": "rivals", "pending_notice": "New plan at 19 dollars"}],
}


class Snapshot(unittest.TestCase):
    def test_every_figure_is_computed_in_code(self):
        text = ws.render_snapshot(SNAP, TODAY)
        for expected in ('Total open tasks, counting those in no project: 3.', 'Total completed tasks: 1.', 'Overdue, longest first (1): "Ship pricing page" 7 days late',
                         'Blocked (1): "Go live on billing"', 'High priority (1): "Send supplier order"',
                         'Projects with no tasks at all: "Empty"', 'in 2 days', 'blocked for 4 days',
                         'PROJECT "Pricing": 4 tasks (3 open, 1 completed)', "New plan at 19 dollars"):
            self.assertIn(expected, text)

    def test_long_lists_are_cut_and_say_so(self):
        self.assertIn("more open, not listed", ws.render_snapshot(SNAP, TODAY, max_open=1))


class Matching(unittest.TestCase):
    def test_never_guesses_between_two_tasks(self):
        rows = [{"title": "Draft client report"}, {"title": "Send client report"}]
        hit, near = ws.match_one("client report", rows)
        self.assertIsNone(hit)
        self.assertEqual(len(near), 2)

    def test_finds_the_one_meant(self):
        hit, _ = ws.match_one("the supplier order task", SNAP["tasks"])
        self.assertEqual(hit["title"], "Send supplier order")

    def test_that_one_asks_when_two_were_named(self):
        args = ws.resolve_that_one({"task": "x"}, "mark that one done",
                                   '"Go live on billing" and "Send supplier order".', SNAP["tasks"])
        self.assertEqual(len(args["ambiguous"]), 2)

    def test_names_that_appear_in_no_record(self):
        self.assertEqual(ws.unknown_names("What did Priya say about Lumen?", "Lumen pricing"), ["Priya"])
        self.assertEqual(ws.unknown_names("What is due on Friday for Lumen?", "Lumen pricing"), [])

    def test_drops_fields_the_founder_did_not_mention(self):
        args = {"task": "x", "priority": "high", "status": "in_progress", "due_date": "2026-03-20"}
        kept = ws.only_what_was_asked(args, "bump it to high priority")
        self.assertEqual(kept, {"task": "x", "priority": "high"})

    def test_relative_days_are_worked_out_in_code(self):
        thursday = date(2026, 12, 24)
        for words, expected in (("chase the invoice, due Friday", "2026-12-25"), ("due thursday", "2026-12-31"),
                                ("push it to tomorrow", "2026-12-25"), ("move it to next Monday", "2026-12-28"),
                                ("in 2 weeks", "2027-01-07"), ("call the Friday club", None)):
            self.assertEqual(ws.date_from_words(words, thursday), expected, words)

    def test_it_means_the_task_named_in_the_same_sentence(self):
        tasks = [{"title": "Ship the new pricing page"}, {"title": "Send Hearth supplier purchase order"}]
        said = "I sent the supplier purchase order, mark it done."
        args = {"task": "Send Hearth supplier purchase order", "status": "completed"}
        answered = "Ship the new pricing page and Send Hearth supplier purchase order are overdue."
        self.assertEqual(ws.resolve_that_one(args, said, answered, tasks), args)

    def test_list_questions_stand_alone(self):
        for q in ("What is overdue?", "What is blocked right now?", "Which tasks are due this week?"):
            self.assertTrue(is_records_question(q), q)
        for q in ("How long has it been stuck?", "Which of those is overdue?", "And what is blocked?", "Mark it done"):
            self.assertFalse(is_records_question(q), q)

    def test_that_one_means_the_task_just_named(self):
        args = ws.resolve_that_one({"task": "Send supplier order"}, "ok mark that one in progress",
                                   'The blocked task is "Go live on billing".', SNAP["tasks"])
        self.assertEqual(args["task"], "Go live on billing")


class Routing(unittest.TestCase):
    DEFS = [{"function": {"name": n}} for n in ("task_create", "task_update", "create_watch", "memory_write", "web_search")]

    def names(self, message, previous="", web=False):
        return {d["function"]["name"] for d in select_tool_definitions(self.DEFS, message, previous, web=web)}

    def test_a_question_about_a_change_offers_no_way_to_make_it(self):
        self.assertNotIn("task_update", self.names("Should I mark the supplier order as done?"))
        self.assertIn("task_update", self.names("Can you mark the supplier order as done?"))

    def test_watch_tools_need_a_watch_request(self):
        self.assertNotIn("create_watch", self.names("Any news on competitors?"))
        self.assertIn("create_watch", self.names("Keep an eye on wax prices"))

    def test_request_shapes(self):
        self.assertTrue(is_task_request("add a task to call the bank"))
        self.assertFalse(is_plain_question("Can you put together an investor update?"))
        self.assertTrue(is_plain_question("What's in the investor update project?"))

    def test_claims(self):
        self.assertTrue(claims_a_change("I've marked it as done."))
        self.assertFalse(claims_a_change("The report is still in progress."))


class JobRecords(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"JOB_RECORD_DIR": self.dir.name})
        self.env.start()
        for n in range(3):
            job_record.append({"model": "m", "n": n})

    def tearDown(self):
        self.env.stop()
        self.dir.cleanup()

    def test_intact_ledger_verifies(self):
        self.assertEqual(job_record.verify(job_record.read_records(), job_record.public_key_hex()), (True, None))

    def test_edit_removal_and_foreign_key_are_caught(self):
        records, key = job_record.read_records(), job_record.public_key_hex()
        edited = copy.deepcopy(records)
        edited[1]["body"]["model"] = "other"
        self.assertFalse(job_record.verify(edited, key)[0])
        self.assertFalse(job_record.verify([records[0], records[2]], key)[0])
        with tempfile.TemporaryDirectory() as other, patch.dict(os.environ, {"JOB_RECORD_DIR": other}):
            stranger = job_record.public_key_hex()
        self.assertFalse(job_record.verify(records, stranger)[0])


class McpSurface(unittest.TestCase):
    def test_read_only_unless_allowed(self):
        from scripts.mcp_memory_server import Server

        async def run(allow):
            s = Server(ctx=None, allow_write=allow)
            listed = await s.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            silent = await s.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
            write = await s.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                    "params": {"name": "memory_add", "arguments": {"text": ""}}})
            return [t["name"] for t in listed["result"]["tools"]], silent, write

        names, silent, write = asyncio.run(run(False))
        self.assertNotIn("memory_add", names)
        self.assertIsNone(silent)
        self.assertTrue(write["result"]["isError"])
        self.assertIn("memory_add", asyncio.run(run(True))[0])


if __name__ == "__main__":
    unittest.main()
