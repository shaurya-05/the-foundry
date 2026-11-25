"""
The agent loop must hand the planner a prompt that fits its window and still
contains what the founder needs: the goal, the digest, and the relevant memory.

This drives the REAL run_agent_loop with a fake planner that records the messages
it is given. The live equivalent (real model, real window) is
scripts/verify_context_budget_live.py; this is the part that runs anywhere.

Run:  python -m unittest tests.test_agent_loop_budget -v
No DB / Ollama required.
"""
from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from app.services.context_budget import message_tokens

GOAL = "Who is my cofounder, and what is my dog called?"
COFOUNDER = "The user's cofounder is named JUNIPER-31"
DIGEST_FACT = "the user's dog is named ORCHID-77"
FILL = "We went back and forth on the roadmap, hiring, pricing and the onboarding funnel drop-off. " * 3


def _memory(n_noise=58):
    now = datetime.now(timezone.utc)
    mk = lambda t, d, s: {"text": t, "source": s, "created_at": (now - timedelta(days=d)).isoformat()}
    out = [mk(COFOUNDER, 120, "user_stated")]
    out += [mk(f"Reviewed notes {i} on pricing and agreed the next step with the team", 119 - i, "conversation_digest")
            for i in range(n_noise)]
    return out


class TestLoopPromptFitsWindow(unittest.IsolatedAsyncioTestCase):
    async def _run(self, window: int, turns: int):
        from app.services import agent_loop as al
        from app.services.agent_tools import ToolContext, ToolResult, ToolSpec

        seen: list[list[dict]] = []

        async def complete(messages, **kwargs):
            seen.append([dict(m) for m in messages])
            yield SimpleNamespace(is_final=True, content="done", tool_calls=None)

        provider = MagicMock()
        provider.provider_name = "ollama"
        provider.is_configured.return_value = True
        provider.complete = complete

        entries = _memory()

        async def mem_exec(args, ctx):
            return ToolResult(success=True, content=entries)

        spec = ToolSpec(name="memory_read", description="d", kind="sync", execute=mem_exec,
                        input_schema={"type": "object", "properties": {}})
        # ~1,000 tokens of tool schema, like the real ten tools.
        fake_tools = [{"type": "function", "function": {"name": f"t{i}", "description": FILL, "parameters": {}}}
                      for i in range(10)]
        history = []
        for i in range(turns):
            history += [{"role": "user", "content": f"Turn {i}: {FILL}"},
                        {"role": "assistant", "content": f"Noted {i}. {FILL}"}]

        # The reflection path records metrics to the database; there is none here, and
        # each refused connection is slow and noisy. Metrics are not what this tests.
        with patch.dict(al.TOOL_REGISTRY, {"memory_read": spec}, clear=True), \
             patch.object(al, "get_provider", return_value=provider), \
             patch.object(al, "tool_definitions_for_planner", return_value=fake_tools), \
             patch("app.services.tracing.record_metric_nowait", lambda *a, **k: None), \
             patch("app.services.h3ro_style.get_user_h3ro_style",
                   AsyncMock(side_effect=RuntimeError("no database in a unit test"))), \
             patch.dict("os.environ", {"AGENT_CONTEXT_TOKENS": str(window)}):
            events = [e async for e in al.run_agent_loop(
                GOAL, ToolContext("ws", "u", "t"), max_iterations=1, history=history,
                cross_thread_context=f"Earlier chat: {DIGEST_FACT}. " + FILL)]
        return seen, events, fake_tools

    async def test_long_thread_prompt_fits_and_keeps_what_matters(self):
        seen, events, tools = await self._run(window=4096, turns=40)
        self.assertTrue(seen, "planner was never called")
        msgs = seen[0]
        text = "\n".join(m["content"] for m in msgs)

        self.assertIn(GOAL, [m["content"] for m in msgs], "the goal must never be shed")
        self.assertIn("ORCHID-77", text, "the prior-conversation digest was lost")
        self.assertIn("JUNIPER-31", text, "the relevant OLD memory fact was not selected")
        self.assertNotIn("Turn 0:", text, "the oldest history turn should be shed first")
        self.assertTrue(any(m["content"].startswith("Turn 39:") or m["content"].startswith("Noted 39.")
                            for m in msgs), "the newest history turn should survive")

        # Estimated prompt (messages + tool schemas) must fit the window.
        from app.services.context_budget import estimate_tokens
        total = sum(message_tokens(m) for m in msgs) + estimate_tokens(json.dumps(tools))
        self.assertLessEqual(total, 4096, f"prompt estimated at {total} tokens exceeds the 4096 window")

    async def test_short_thread_is_not_trimmed(self):
        seen, _, _ = await self._run(window=4096, turns=1)
        text = "\n".join(m["content"] for m in seen[0])
        self.assertIn("Turn 0:", text)
        self.assertIn("ORCHID-77", text)

    async def test_bigger_window_keeps_more_history(self):
        small, _, _ = await self._run(window=4096, turns=30)
        big, _, _ = await self._run(window=16384, turns=30)
        self.assertGreater(len(big[0]), len(small[0]))

    async def test_memory_is_rendered_compact_not_as_json(self):
        seen, _, _ = await self._run(window=4096, turns=3)
        mem = next(m["content"] for m in seen[0] if m["content"].startswith("[memory_read result"))
        self.assertNotIn('"source"', mem)
        self.assertNotIn('"created_at"', mem)
        self.assertIn("- ", mem)


if __name__ == "__main__":
    unittest.main()
