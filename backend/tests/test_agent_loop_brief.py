"""
"What should I focus on?" gets the daily brief deterministically, like memory does.

Measured on the real local planner: told only to call daily_brief first, a 7B model did so in 3 of 6
trials, and the 3 that skipped it answered from memory with no fact from the founder's actual work.
So the loop calls it itself when the question is a focus question. These tests pin that behaviour
and, as important, that it does NOT fire on questions that merely contain similar words.

Run:  python -m unittest tests.test_agent_loop_brief -v
"""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from app.services.agent_loop import looks_like_focus_goal

FOCUS = [
    "What should I focus on this week?", "what should i work on", "What should I prioritise today",
    "what should I do today?", "Where should I start?", "where do I begin", "What's at risk?", "what is on fire right now",
    "What's urgent", "what's slipping", "Give me my morning brief", "give me today's briefing", "brief me",
    "catch me up", "What changed this week?", "what has changed since Monday", "what am I missing",
    "What needs my attention?", "what are my top priorities", "my priorities", "How are my ventures doing?",
]
NOT_FOCUS = [
    "hey what's up", "Search the web for the latest AI funding news.", "Help me prepare for an investor conversation.",
    "What files do I have available?", "tell me a joke", "write a brief on competitor pricing", "I need to focus",
    "what should I do about my taxes", "what should I name the company", "how do I prioritise a backlog in general",
    "", "   ",
]


class TestIntentPattern(unittest.TestCase):
    def test_focus_questions_match(self):
        for q in FOCUS:
            self.assertTrue(looks_like_focus_goal(q), q)

    def test_questions_that_only_look_similar_do_not(self):
        for q in NOT_FOCUS:
            self.assertFalse(looks_like_focus_goal(q), q)

    def test_none_is_safe(self):
        self.assertFalse(looks_like_focus_goal(None))   # type: ignore[arg-type]


class TestLoopCallsTheBrief(unittest.IsolatedAsyncioTestCase):
    async def _run(self, goal: str, with_tool: bool = True):
        from app.services import agent_loop as al
        from app.services.agent_tools import ToolContext, ToolResult, ToolSpec

        seen: list[list[dict]] = []

        async def complete(messages, **kw):
            seen.append([dict(m) for m in messages])
            yield SimpleNamespace(is_final=True, content="done", tool_calls=None)

        provider = MagicMock()
        provider.provider_name = "ollama"
        provider.is_configured.return_value = True
        provider.complete = complete

        calls = []

        async def mem(args, ctx):
            return ToolResult(success=True, content=[])

        async def brief(args, ctx):
            calls.append(ctx.user_id)
            return ToolResult(success=True, content={"headline": "2 things need you.", "do_next": [{"text": 'Finish "Ship pricing"'}]})

        reg = {"memory_read": ToolSpec(name="memory_read", description="d", kind="sync", execute=mem,
                                       input_schema={"type": "object", "properties": {}})}
        if with_tool:
            reg["daily_brief"] = ToolSpec(name="daily_brief", description="d", kind="sync", execute=brief,
                                          input_schema={"type": "object", "properties": {}})
        with patch.dict(al.TOOL_REGISTRY, reg, clear=True), \
             patch.object(al, "get_provider", return_value=provider), \
             patch.object(al, "tool_definitions_for_planner", return_value=[]), \
             patch("app.services.tracing.record_metric_nowait", lambda *a, **k: None), \
             patch("app.services.h3ro_style.get_user_h3ro_style", AsyncMock(side_effect=RuntimeError("no db"))):
            events = [e async for e in al.run_agent_loop(goal, ToolContext("ws", "u", "t"), max_iterations=1,
                                                         history=[], cross_thread_context=None)]
        return events, seen, calls

    async def test_a_focus_question_calls_the_brief_before_the_model_speaks(self):
        events, seen, calls = await self._run("What should I focus on this week?")
        self.assertEqual(calls, ["u"])
        trace = [(e["type"], e.get("tool")) for e in events]
        self.assertIn(("agent_tool_call", "daily_brief"), trace)
        self.assertIn(("agent_observation", "daily_brief"), trace)
        self.assertLess(trace.index(("agent_tool_call", "daily_brief")), trace.index(("agent_final", None)))
        joined = "\n".join(m["content"] for m in seen[0])
        self.assertIn("[daily_brief result", joined)
        self.assertIn('Finish \\"Ship pricing\\"', joined)           # the model is given the brief's own words

    async def test_the_brief_arrives_after_memory_and_the_goal_is_still_last_user_intent(self):
        _, seen, _ = await self._run("What should I focus on this week?")
        order = [m["content"][:30] for m in seen[0] if m["role"] == "user"]
        self.assertTrue(order[0].startswith("What should I focus"))
        self.assertTrue(order[1].startswith("[memory_read result"))
        self.assertTrue(order[2].startswith("[daily_brief result"))

    async def test_other_questions_never_trigger_it(self):
        for q in ("hey what's up", "write a brief on competitor pricing", "What files do I have available?"):
            _, seen, calls = await self._run(q)
            self.assertEqual(calls, [], q)
            self.assertNotIn("[daily_brief result", "\n".join(m["content"] for m in seen[0]))

    async def test_without_the_tool_registered_the_loop_just_carries_on(self):
        events, seen, calls = await self._run("What should I focus on this week?", with_tool=False)
        self.assertEqual(calls, [])
        self.assertIn("agent_final", [e["type"] for e in events])

    async def test_a_failing_brief_does_not_fail_the_turn(self):
        from app.services import agent_loop as al
        from app.services.agent_tools import ToolContext, ToolResult, ToolSpec

        async def boom(args, ctx):
            return ToolResult(success=False, error="database unavailable")

        async def mem(args, ctx):
            return ToolResult(success=True, content=[])

        async def complete(messages, **kw):
            yield SimpleNamespace(is_final=True, content="done", tool_calls=None)

        provider = MagicMock(provider_name="ollama", complete=complete)
        provider.is_configured.return_value = True
        reg = {"memory_read": ToolSpec(name="memory_read", description="d", kind="sync", execute=mem, input_schema={}),
               "daily_brief": ToolSpec(name="daily_brief", description="d", kind="sync", execute=boom, input_schema={})}
        with patch.dict(al.TOOL_REGISTRY, reg, clear=True), patch.object(al, "get_provider", return_value=provider), \
             patch.object(al, "tool_definitions_for_planner", return_value=[]), \
             patch("app.services.tracing.record_metric_nowait", lambda *a, **k: None), \
             patch("app.services.h3ro_style.get_user_h3ro_style", AsyncMock(side_effect=RuntimeError("no db"))):
            events = [e async for e in al.run_agent_loop("What should I focus on?", ToolContext("ws", "u", "t"),
                                                         max_iterations=1, history=[], cross_thread_context=None)]
        obs = next(e for e in events if e["type"] == "agent_observation" and e.get("tool") == "daily_brief")
        self.assertEqual(obs["result"], {"error": "database unavailable"})
        self.assertIn("agent_final", [e["type"] for e in events])


if __name__ == "__main__":
    unittest.main()
