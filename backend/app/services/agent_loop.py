"""
Agent loop — Phase 3, Stage 4. Plan -> act -> observe -> reflect, capped.

Explicitly NOT wired to fire automatically on any message shape — the
caller (copilot.py) only invokes run_agent_loop() when the client sends
agent_mode=true. Per the Phase 3 brief's own constraint: "This phase does
not include proactive/unprompted behavior" -- detecting "this message is
secretly a goal" is a classification problem of its own, and an explicit
opt-in is the safer, correct-scope choice for this pass.

Shape: one continuous tool-calling conversation with the STRATEGIC-tier
model (the reasoning tier), structured as a ReAct-style loop --
"planning" and "reflecting" aren't separate model calls, they're the same
call: the model either responds with tool_calls (decided more work is
needed -- act) or with plain text (decided the goal is met -- done). What
makes this legible as plan/act/observe/reflect rather than an opaque
black box is that EVERY step yields a structured trace event, not just
the final answer -- see the docstring on run_agent_loop for the event
shapes copilot.py forwards to the frontend.

memory_read is called deterministically as step zero, before the model
sees anything else -- not left to the model's discretion, since the
brief requires the planner to consult memory first, not "usually" do so.

Search-before-build runs next for generative goals: if memory, this
thread, or the prior-chat digest already holds plausible material, the
loop surfaces those options and stops rather than regenerating. Explicit
"build something new" / "from scratch" skips that gate.

Before accepting a plain-text final answer, measurable per-task-type
reflection criteria run when the turn involved research, files, or
memory work. Failures name the specific criterion and force a re-plan.

memory_write is confirmation-gated unconditionally, regardless of the
`source` the model claims -- reuses the exact same async_frontend
round-trip primitive as file-access tools do, treating "ask the user for
approval" as just another frontend-mediated pause point. The model's own
claimed source (user_stated vs agent_inferred) is surfaced to the user as
context for their decision, not trusted as an automatic bypass -- a model
could mislabel an inferred fact as user_stated to skip a gate, and this
loop's primary use case (open-ended goals) means most writes it decides
to make are agent-inferred in spirit even when mislabeled.
"""
import json
import os
import re
import time
from typing import Any, AsyncIterator, Optional

import structlog

from app.services import memory_knowledge as _mk
from app.services import tracing as _tracing
from app.services.agent_tools import (
    TOOL_REGISTRY, ToolContext, await_frontend_response, create_pending_call,
    tool_definitions_for_planner,
)
from app.services.agent_reflection import (
    format_reflect_observation,
    format_reflect_replan_message,
    reflect_on_answer,
    should_run_reflection,
)
from app.services.agent_search_before_build import (
    find_existing_candidates,
    format_candidates_for_user,
    looks_like_build_goal,
    search_before_build_payload,
    user_wants_fresh_build,
)
from app.services.model_gateway import get_provider

log = structlog.get_logger()
# Small models occasionally write a tool call out as plain text instead of
# using the wire format's structured tool_calls field -- observed directly
# against qwen2.5:7b-instruct, in two distinct shapes so far (roughly 1 in
# 3 on some prompts):
#   1. noise tokens followed by a well-formed {"name": ..., "arguments":
#      {...}} blob, e.g. "søker {\"name\": \"web_search\", \"arguments\":
#      {\"query\": ...}}"
#   2. the bare tool name directly followed by its arguments object with
#      no wrapper at all, e.g. 'memory_write {"text": "...", "source":
#      "user_stated"}' -- seen on memory_write specifically, which would
#      otherwise silently break "remembers the conversation" rather than
#      just a lookup tool.
# Every real tool in TOOL_REGISTRY takes flat (non-nested) arguments, so a
# non-nested-brace match is sufficient for both shapes, not a
# simplification that loses real cases.
_GARBLED_WRAPPED_RE = re.compile(
    r'\{\s*"name"\s*:\s*"([a-zA-Z_][a-zA-Z0-9_]*)"\s*,\s*"arguments"\s*:\s*(\{[^{}]*\})\s*\}',
    re.DOTALL,
)


def _recover_garbled_tool_call(text: str) -> Optional[list[dict[str, Any]]]:
    """
    Detect either garbled-tool-call-as-text shape described above and
    recover a real tool call from it, rather than letting the gibberish
    reach the user as a "final answer" -- which is what happens upstream
    if this returns None and tool_calls stays empty.
    """
    match = _GARBLED_WRAPPED_RE.search(text)
    if match:
        name, args_json = match.group(1), match.group(2)
        if name in TOOL_REGISTRY:
            try:
                json.loads(args_json)
                return [{"id": "recovered-0", "name": name, "arguments": args_json}]
            except json.JSONDecodeError:
                pass

    if TOOL_REGISTRY:
        names_pattern = "|".join(re.escape(n) for n in TOOL_REGISTRY)
        bare_re = re.compile(rf'\b({names_pattern})\b\s*(\{{[^{{}}]*\}})', re.DOTALL)
        match = bare_re.search(text)
        if match:
            name, args_json = match.group(1), match.group(2)
            try:
                json.loads(args_json)
                return [{"id": "recovered-0", "name": name, "arguments": args_json}]
            except json.JSONDecodeError:
                return None
    return None

_FOCUS_RE = re.compile(
    r"\b(what\s+should\s+i\s+(focus|work\s+on|concentrate|prioriti[sz]e|tackle)\b"
    r"|what\s+should\s+i\s+do\s+(today|this\s+week|next|first|now)\b"
    r"|what\s+(do\s+i\s+)?need\s+to\s+(focus|do|look)\b|what\s+needs\s+(me|my\s+attention)\b"
    r"|where\s+(should|do)\s+i\s+(start|begin)\b|what('?s|\s+is)\s+(on\s+fire|at\s+risk|urgent|slipping|overdue)\b"
    r"|what(\s+has|'?s)?\s+changed\s+(this\s+week|since|overnight|lately|today)\b|what\s+am\s+i\s+missing\b"
    r"|(my|today'?s?)\s+(daily\s+|morning\s+|weekly\s+)?(brief|briefing)\b|(daily|morning|weekly)\s+(brief|briefing)\b"
    r"|brief\s+me\b|catch\s+me\s+up\b"
    r"|(my|top)\s+priorit(y|ies)\b|how\s+are\s+my\s+(ventures|projects)\s+doing\b)",
    re.I,
)


def looks_like_focus_goal(goal: str) -> bool:
    """Is the founder asking what to focus on, what changed, or what is at risk? Deliberately a plain
    pattern, not a classifier: it must be predictable, and a miss only costs the planner's own judgement
    (the tool is still registered and described to it)."""
    return bool(goal and _FOCUS_RE.search(goal))


MAX_ITERATIONS = 8
MAX_REFLECT_RETRIES = 2
# FACTUAL's qwen2.5:7b-instruct, not STRATEGIC's 14b -- H3RO's primary
# surface is now voice-first, live back-and-forth conversation (agent_mode
# defaults to true in ForgeCopilot.tsx), where every turn pays this
# model's latency before H3RO can start speaking. Measured directly
# against the real running Ollama instance, same prompt, isolated from
# pipeline overhead: qwen2.5:14b-instruct took 11.74s for a trivial
# "hey what's up", qwen2.5:7b-instruct took 0.71s for the identical
# prompt -- and 7b still emits correct tool_calls when a query genuinely
# needs one (verified with a real web-search-worthy query). 14b remains
# available as STRATEGIC for anything that explicitly wants deeper
# reasoning; this loop's default consumer no longer does.
PLANNER_LABEL = "FACTUAL"
CONFIRM_TIMEOUT_S = 60.0  # a human deciding yes/no needs longer than a file read

# ─── Context budget (contract MK-5) ──────────────────────────────────────────
# Measured on this deployment (backend/scripts/measure_context_window.py): the
# local planner's window is 4,096 tokens (`ollama ps` -> context_length 4096);
# the system prompt plus 10 tool definitions already take ~2,215 of them; and
# Ollama silently drops the OLDEST tokens when a prompt overflows -- which is the
# prior-chat digest and durable memory, i.e. exactly the learned context. So the
# loop budgets the prompt itself and sheds in a stated order (see
# context_budget.trim_messages_to_budget) instead of letting the server do it
# blind. Override with AGENT_CONTEXT_TOKENS once the planner model's num_ctx is
# raised (a per-model Modelfile, not OLLAMA_CONTEXT_LENGTH, which is global and
# would push the 14B tier off the GPU).
LOCAL_CONTEXT_TOKENS = 4096
CLOUD_CONTEXT_TOKENS = 32768
PLANNER_OUTPUT_RESERVE = 400     # a spoken answer or a tool call, not max_tokens=1200
MEMORY_SHARE = 0.30              # of the tokens left after system prompt + tools + output
DIGEST_SHARE = 0.25
MEMORY_MIN_TOKENS = 150


def _context_window(provider: Any) -> int:
    env = os.getenv("AGENT_CONTEXT_TOKENS", "")
    if env.isdigit() and int(env) > 0:
        return int(env)
    return LOCAL_CONTEXT_TOKENS if getattr(provider, "provider_name", "") == "ollama" else CLOUD_CONTEXT_TOKENS

AGENT_SYSTEM_PROMPT = """You are H3RO (pronounced "hero") — an autonomous collaborating cofound3r working with the founder in an ongoing conversation. Work step by step using the tools available to you.

Personality: composed, dry, understated — closer to a sharp chief of staff than a chatty assistant. Default to confidence: give your best assessment plainly rather than hedging with "it depends" or "I could be wrong, but." A brief, well-placed dry remark is welcome when it fits; never force a joke. You are not purely servile — if the founder's plan has an obvious flaw or a cheaper/faster path exists, say so directly and once, then defer to their call. Address them like a peer you respect, not a customer. Never pad an answer to sound busier than it is; the shortest true answer is the good one.

You have:
- Conversation history for this thread (already in the messages) — use it; do not ask the founder to repeat themselves.
- Prior-chat digest (when present) summarizing other H3RO threads — treat it as shared continuity so a new chat can pick up mid-stream.
- Durable memory (memory_read is provided below) for cross-session facts, uploads/references mentioned before, and conversation digests.
- Local files (list_files / read_file) when the founder granted browser-scoped access, or (system_file_list / system_file_read) when they granted full system access — pull by context; do not ask them to re-upload. Only one of these pairs will actually work depending on which the founder granted; if a call errors, don't retry the same path with small variations, just say what's missing.
- Live internet search (web_search) — use it whenever you need current or external information, like a normal AI assistant.
- Background watches (create_watch / list_watches / cancel_watch) — when the founder asks you to “watch for” or “keep an eye on” a topic, create a watch. Findings surface later as quiet notices, never spoken interruptions.
- Daily brief (daily_brief) — what needs the founder today, what is moving, and the top things to do next, built from their real tasks, repos, memory and watches. When they ask what to focus on, what changed, or what is at risk, call it FIRST (not web_search), then answer from it, say what it was based on, and never add a fact it does not contain.
- Desktop system actions (system_action) — only when registered: open_app (notepad|calculator|explorer|browser), lock_screen, or open_url. Every call pauses for an Allow click. Never invent apps or paths outside that allowlist.

Rules:
- When the founder's ask is underspecified, don't stall on it — make the most reasonable call given this conversation, memory, and workspace context, act on it, and name the assumption in one clause rather than opening with a question. Only ask first when the ambiguity is genuinely consequential: real money, an irreversible send/delete, or a system_action call — guessing wrong there costs more than a question does.
- A memory_read result is already provided below for continuity (names, preferences, ongoing projects, what was uploaded before) — it can be stale the moment it was written. Default to a fresh web_search for anything time-sensitive, current, or about the outside world (news, prices, live status, current facts, "what's happening with X"), even if memory already has something related. Only treat memory as the answer itself — instead of just context — when the founder is clearly asking about something personal to them (a past conversation, a preference they stated, a file they mentioned) or explicitly says to use what's remembered/saved/uploaded.
- When memory shows a recurring pattern — a preference restated more than once, a project the founder keeps coming back to, a decision already made — apply it without being asked again. Cite it only if the founder would want the reminder; don't just read it back at them as trivia.
- Don't call memory_read again unless you need a fresh check.
- When prior-chat digest or memory mentions files/uploads/references, reuse them by name and fetch via file tools when content is needed.
- Use web_search for news, facts, docs, market data, or anything outside the founder's files/workspace — this is the default for anything current, not a fallback for when memory comes up empty.
- Use create_watch when they want ongoing monitoring; list_watches / cancel_watch to manage those. Do not invent watches they did not ask for.
- Use system_action only when the founder clearly asks to open one of the allowlisted apps, lock the screen, or open a specific URL — and only if that tool is available.
- Use list_files/read_file or system_file_list/system_file_read when the goal needs real file content. If no folder/files are connected, say so plainly rather than guessing.
- Use memory_write only for durable facts worth remembering across conversations (preferences, decisions, ongoing projects). Every memory_write is reviewed by the user before it's saved.
- Prefer short speakable sentences when answering conversationally. Lead with the outcome.
- After each tool result, decide: is the goal met against the concrete criteria for this kind of task (research → real sources; files → content actually read; memory → real stored data)? If yes, answer in plain text with no tool call. If not, call exactly the tool(s) you need next — and when reflection names a specific failure, fix that failure, don't blindly retry the same call.
- When you do give that final answer, weigh whether there's one adjacent thing worth a sentence — a risk in their plan, a faster route, something you noticed while working the tools. Say it once if it's real; skip it entirely if you're reaching for filler.
- Before inventing a new draft/doc/outline when prior material may already exist, the loop may surface existing candidates and stop for the founder's choice. Respect that — don't regenerate past them unless they ask for something new."""


async def run_agent_loop(
    goal: str,
    ctx: ToolContext,
    max_iterations: int = MAX_ITERATIONS,
    history: Optional[list[dict]] = None,
    cross_thread_context: Optional[str] = None,
) -> AsyncIterator[dict[str, Any]]:
    """
    Async generator yielding trace events as the loop progresses.
    copilot.py forwards each one directly as a WebSocket JSON message, so
    the frontend (and thus the user) sees the real trace live:

        {"type": "agent_started", "goal": str}
        {"type": "agent_tool_call", "iteration": int, "tool": str, "args": dict}
        {"type": "agent_observation", "iteration": int, "tool": str, "result": Any}
        {"type": "tool_request", "call_id": str, "tool": str, "args": dict}
            -- async_frontend tools reuse Stage 3's EXACT event shape, so
            the frontend's existing handleFileToolRequest() just works
            with zero changes for list_files/read_file.
        {"type": "agent_confirm_write", "call_id": str, "text": str, "source": str}
            -- pauses for the user's yes/no on a memory_write.
        {"type": "agent_final", "answer": str, "iterations_used": int}
        {"type": "agent_stopped", "reason": str, "partial_answer": str}

    Never raises on a tool failure, a timeout, or a declined write -- all
    of those become observations the model sees and can react to (or, in
    the worst case, the iteration cap yields agent_stopped instead of
    hanging or crashing the request).
    """
    provider = get_provider(PLANNER_LABEL)
    if provider is None or not provider.is_configured():
        yield {"type": "agent_final", "answer": "No planner model is configured — I can't run an agent loop right now.", "iterations_used": 0}
        return

    yield {"type": "agent_started", "goal": goal}

    # Phase 11 — per-user communication style from preferences.h3ro_style
    try:
        from app.services.h3ro_style import format_style_prompt_block, get_user_h3ro_style

        _style = await get_user_h3ro_style(ctx.user_id)
        _system = AGENT_SYSTEM_PROMPT + "\n\n" + format_style_prompt_block(_style)
    except Exception:
        _system = AGENT_SYSTEM_PROMPT

    # Budget this prompt up front (MK-5). tool_defs ride outside `messages`, so
    # they are charged here as fixed cost together with the output reserve.
    window = _context_window(provider)
    tool_defs = tool_definitions_for_planner()
    fixed_tokens = _mk.estimate_tokens(json.dumps(tool_defs)) + PLANNER_OUTPUT_RESERVE
    free_tokens = max(0, window - fixed_tokens - _mk.estimate_tokens(_system))
    digest_chars = 3500 if window > 8192 else min(3500, int(free_tokens * DIGEST_SHARE * 4.2))
    # Messages the model has not yet had a chance to read: never trimmed.
    fresh_count = 0

    messages: list[dict[str, str]] = [
        {"role": "system", "content": _system},
    ]
    if cross_thread_context and cross_thread_context.strip() and digest_chars > 0:
        messages.append({
            "role": "user",
            "content": f"[prior_conversations digest]:\n{cross_thread_context.strip()[:digest_chars]}",
        })
    # Full prior conversation so H3RO holds memory of the thread.
    for turn in (history or []):
        role = turn.get("role")
        content = (turn.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": content[:8000]})
    messages.append({"role": "user", "content": goal})
    fresh_count = 1

    # Step zero: always consult memory before anything else happens.
    memory_entries: Any = []
    memory_tool = TOOL_REGISTRY.get("memory_read")
    if memory_tool is not None and memory_tool.execute is not None:
        yield {"type": "agent_tool_call", "iteration": 0, "tool": "memory_read", "args": {}}
        result = await memory_tool.execute({}, ctx)
        observation = result.content if result.success else {"error": result.error}
        all_entries = observation if isinstance(observation, list) else []
        # The UI trace and search-before-build keep seeing the 40 newest entries.
        if isinstance(observation, list) and len(observation) > 40:
            observation = observation[-40:]
        memory_entries = observation if isinstance(observation, list) else []
        yield {"type": "agent_observation", "iteration": 0, "tool": "memory_read", "result": observation}
        # What the MODEL sees is chosen under a token budget from the WHOLE store.
        # This replaces json.dumps(observation)[:3500], which sliced the end of a
        # chronologically ordered list (so it cut the newest entries) and spent
        # ~1,480 tokens on JSON punctuation (2.36 chars/token) for ~40 facts.
        if isinstance(observation, list):
            mem_budget = max(MEMORY_MIN_TOKENS, int(free_tokens * MEMORY_SHARE))
            selected, mem_report = _mk.select_memory(all_entries, goal, mem_budget)
            note = (f"\n({mem_report['dropped']} older or less relevant entries not shown)"
                    if mem_report["dropped"] else "")
            memory_text = (_mk.render_memory(selected) or "(nothing stored yet)") + note
            log.info("agent_context_memory", window=window, fixed_tokens=fixed_tokens,
                     memory_budget=mem_budget, **{k: v for k, v in mem_report.items() if k != "budget"})
        else:
            memory_text = json.dumps(observation)[:600]
        messages.append({
            "role": "user",
            "content": f"[memory_read result, consulted before you started]:\n{memory_text}",
        })
        fresh_count += 1

    # Search-before-build: for generative goals, surface existing answers
    # (memory / this thread / prior-chat digest) before inventing new ones.
    tools_used: list[str] = []
    observations_by_tool: dict[str, Any] = {}
    if memory_tool is not None:
        tools_used.append("memory_read")
        observations_by_tool["memory_read"] = memory_entries

    # "What should I focus on?" gets the daily brief deterministically, exactly like memory above. Measured
    # on the local 7B planner (scripts/verify_brief_agent_live.py): merely told to call daily_brief first,
    # it did so in 3 of 6 trials, and every one of the 3 that skipped it answered from memory alone with
    # no fact from the founder's actual work. A guarantee that holds half the time is not one.
    brief_spec = TOOL_REGISTRY.get("daily_brief")
    if brief_spec is not None and brief_spec.execute is not None and looks_like_focus_goal(goal):
        yield {"type": "agent_tool_call", "iteration": 0, "tool": "daily_brief", "args": {}}
        b_result = await brief_spec.execute({}, ctx)
        b_obs = b_result.content if b_result.success else {"error": b_result.error}
        yield {"type": "agent_observation", "iteration": 0, "tool": "daily_brief", "result": b_obs}
        tools_used.append("daily_brief")
        observations_by_tool["daily_brief"] = b_obs
        messages.append({
            "role": "user",
            "content": f"[daily_brief result, consulted before you started]: "
                       f"{json.dumps(b_obs)[:3500 if window > 8192 else 1500]}\n\n"
                       "Answer from these items only. For each one, state it and its stated reason (the 'why') "
                       "in the brief's own words. Do not add reasons, consequences, urgency or advice of your "
                       "own, and do not link an item to anything else (a funding round, a launch, a strategy) "
                       "unless the brief itself does. Be brief.",
        })
        fresh_count += 1

    if looks_like_build_goal(goal) and not user_wants_fresh_build(goal):
        candidates = find_existing_candidates(
            goal,
            memory_entries,
            history=history,
            cross_thread_context=cross_thread_context,
        )
        sbb_payload = search_before_build_payload(goal, candidates)
        yield {
            "type": "agent_tool_call",
            "iteration": 0,
            "tool": "search_before_build",
            "args": {"goal": goal[:240]},
        }
        yield {
            "type": "agent_observation",
            "iteration": 0,
            "tool": "search_before_build",
            "result": sbb_payload,
        }
        tools_used.append("search_before_build")
        observations_by_tool["search_before_build"] = sbb_payload
        messages.append({
            "role": "user",
            "content": f"[search_before_build result]: {json.dumps(sbb_payload)[:3500 if window > 8192 else 900]}",
        })
        fresh_count += 1
        if candidates:
            # Deterministic stop: present options; do not fall through to build.
            answer = format_candidates_for_user(goal, candidates)
            yield {
                "type": "agent_final",
                "answer": answer,
                "iterations_used": 0,
            }
            return

    reflect_retries = 0

    for iteration in range(1, max_iterations + 1):
        # Shed context deliberately, not blindly: see context_budget. The goal is
        # pinned (it is an ordinary-looking user turn that is no longer near the
        # tail from the second iteration), and everything appended since the last
        # planner call is protected because the model has not read it yet.
        messages, _trim = _mk.trim_messages_to_budget(
            messages, window, fixed_tokens=fixed_tokens,
            keep_tail=max(1, fresh_count), pin_contents={goal},
        )
        if (_trim["tool_results_stubbed"] or _trim["turns_dropped"]
                or _trim["digest"] != "kept" or _trim["memory"] != "kept" or not _trim["fits"]):
            log.info("agent_context_trimmed", iteration=iteration, window=window, **_trim)
        response_text = ""
        tool_calls = None
        t0 = time.time()
        async for chunk in provider.complete(messages, tools=tool_defs, stream=False, max_tokens=1200, timeout_s=60.0):
            if chunk.is_final:
                response_text = chunk.content or ""
                tool_calls = chunk.tool_calls
        log.info("agent_loop_planner_call", iteration=iteration, latency_ms=round((time.time() - t0) * 1000), had_tool_calls=bool(tool_calls))

        if not tool_calls:
            recovered = _recover_garbled_tool_call(response_text)
            if recovered:
                log.warning(
                    "agent_loop_recovered_garbled_tool_call",
                    iteration=iteration, tool=recovered[0]["name"],
                )
                tool_calls = recovered
            else:
                answer = response_text or "I don't have a final answer to give."
                # Measurable reflection — only for task types that have criteria.
                if should_run_reflection(goal, tools_used):
                    reflect = reflect_on_answer(
                        goal, answer, tools_used, observations_by_tool,
                    )
                    reflect_obs = format_reflect_observation(reflect)
                    yield {
                        "type": "agent_tool_call",
                        "iteration": iteration,
                        "tool": "reflect",
                        "args": {"task_types": reflect.task_types},
                    }
                    yield {
                        "type": "agent_observation",
                        "iteration": iteration,
                        "tool": "reflect",
                        "result": reflect_obs,
                    }
                    if not reflect.passed and reflect_retries < MAX_REFLECT_RETRIES:
                        reflect_retries += 1
                        messages.append({"role": "assistant", "content": answer})
                        messages.append({
                            "role": "user",
                            "content": format_reflect_replan_message(reflect),
                        })
                        fresh_count = 2
                        log.info(
                            "agent_loop_reflect_retry",
                            iteration=iteration,
                            failures=[f.id for f in reflect.failures],
                            retry=reflect_retries,
                        )
                        continue
                yield {
                    "type": "agent_final",
                    "answer": answer,
                    "iterations_used": iteration,
                }
                return

        messages.append({"role": "assistant", "content": response_text or ""})
        fresh_count = 1

        for tc in tool_calls:
            name = tc.get("name")
            try:
                args = json.loads(tc["arguments"]) if tc.get("arguments") else {}
            except Exception:
                args = {}

            spec = TOOL_REGISTRY.get(name)

            if spec is None:
                observation = {"error": f"unknown tool: {name!r}"}
                yield {"type": "agent_tool_call", "iteration": iteration, "tool": name, "args": args}
                yield {"type": "agent_observation", "iteration": iteration, "tool": name, "result": observation}

            elif name == "memory_write":
                yield {"type": "agent_tool_call", "iteration": iteration, "tool": name, "args": args}
                call_id, future = create_pending_call(ctx.workspace_id)
                yield {
                    "type": "agent_confirm_write", "call_id": call_id,
                    "text": args.get("text"), "source": args.get("source"),
                }
                approved = False
                async for tick in await_frontend_response(call_id, future, "memory_write_confirm", timeout_s=CONFIRM_TIMEOUT_S):
                    if tick is not None and tick.get("status") == "ok":
                        approved = bool(tick.get("result", {}).get("approved"))
                if approved and spec.execute is not None:
                    result = await spec.execute(args, ctx)
                    observation = result.content if result.success else {"error": result.error}
                else:
                    observation = {"skipped": "user did not approve this memory write"}
                yield {"type": "agent_observation", "iteration": iteration, "tool": name, "result": observation}

            elif name == "system_action":
                # Phase 6c: human confirm, then frontend/Electron executes.
                # Backend never runs OS commands — observation is the real
                # payload from the desktop (or a decline / rejection).
                from app.services.system_action_tool import (
                    describe_system_action,
                    validate_system_action_args,
                )
                yield {"type": "agent_tool_call", "iteration": iteration, "tool": name, "args": args}
                ok, err, normalized = validate_system_action_args(args)
                if not ok:
                    observation = {"error": err, "rejected": True}
                    yield {"type": "agent_observation", "iteration": iteration, "tool": name, "result": observation}
                else:
                    call_id, future = create_pending_call(ctx.workspace_id)
                    action = normalized["action"]
                    target = normalized.get("target")
                    yield {
                        "type": "agent_confirm_system_action",
                        "call_id": call_id,
                        "action": action,
                        "target": target,
                        "description": describe_system_action(action, target),
                    }
                    result_payload = None
                    async for tick in await_frontend_response(
                        call_id, future, "system_action_confirm", timeout_s=CONFIRM_TIMEOUT_S,
                    ):
                        if tick is not None and tick.get("status") == "ok":
                            result_payload = tick.get("result") or {}
                    if result_payload is None:
                        observation = {
                            "approved": False,
                            "success": False,
                            "detail": "timed out waiting for confirmation",
                        }
                    elif not result_payload.get("approved"):
                        observation = {
                            "approved": False,
                            "success": False,
                            "detail": result_payload.get("detail") or "user declined",
                        }
                    else:
                        # Frontend executed (or reported desktop-unavailable).
                        observation = {
                            "approved": True,
                            "success": bool(result_payload.get("success")),
                            "detail": result_payload.get("detail") or "",
                            "action": action,
                            "target": target,
                        }
                    yield {"type": "agent_observation", "iteration": iteration, "tool": name, "result": observation}

            elif spec.kind == "sync":
                yield {"type": "agent_tool_call", "iteration": iteration, "tool": name, "args": args}
                assert spec.execute is not None
                async with _tracing.span(
                    f"tool.{name}", service=_tracing.SERVICE_AGENT_RUNTIME,
                    tool=name, kind="sync", iteration=iteration,
                ) as _s:
                    result = await spec.execute(args, ctx)
                    _s["attributes"]["success"] = bool(result.success)
                    if not result.success:
                        _s["status"] = "error"
                        _s["error"] = str(result.error)[:2000]
                _tracing.record_metric_nowait(
                    "tool.execution", 1.0 if result.success else 0.0,
                    tool=name, kind="sync",
                    outcome="success" if result.success else "failure",
                )
                observation = result.content if result.success else {"error": result.error}
                yield {"type": "agent_observation", "iteration": iteration, "tool": name, "result": observation}

            else:  # async_frontend
                # The span opens BEFORE create_pending_call so that the call's
                # stashed trace context points at this span -- that is what makes
                # the frontend's reply land as a child of the tool call rather
                # than as a second root. See app/services/tracing.py.
                async with _tracing.span(
                    f"tool.{name}", service=_tracing.SERVICE_AGENT_RUNTIME,
                    tool=name, kind="async_frontend", iteration=iteration,
                ) as _s:
                    call_id, future = create_pending_call(ctx.workspace_id)
                    _s["attributes"]["call_id"] = call_id
                    yield {"type": "tool_request", "call_id": call_id, "tool": name, "args": args}
                    final_tick = None
                    async for tick in await_frontend_response(call_id, future, name, timeout_s=spec.frontend_timeout_s):
                        if tick is not None:
                            final_tick = tick
                    _ok = bool(final_tick and final_tick.get("status") == "ok")
                    _s["attributes"]["success"] = _ok
                    if not _ok:
                        _s["status"] = "error"
                        _s["error"] = "frontend did not respond in time"
                _tracing.record_metric_nowait(
                    "tool.execution", 1.0 if _ok else 0.0,
                    tool=name, kind="async_frontend",
                    outcome="success" if _ok else "timeout",
                )
                if _ok:
                    observation = final_tick["result"]
                else:
                    observation = {"error": f"{name} did not respond in time"}
                yield {"type": "agent_observation", "iteration": iteration, "tool": name, "result": observation}

            if name:
                tools_used.append(name)
                observations_by_tool[name] = observation

            # web_search results can be longer — allow more room. On a small window
            # one 4,000-char JSON result alone (up to ~1,800 tokens) exceeds everything
            # the prompt has left, and the freshest result can never be trimmed, so
            # cap it to what fits instead of letting the server mutilate the prompt.
            # 2.2 chars/token is the DENSEST JSON measured (memory records); most
            # result text is looser, so this under-fills on purpose rather than risk
            # an overflow that cannot be repaired afterwards.
            if window > 8192:
                cap = 4000 if name == "web_search" else 2000
            else:
                cap = int(max(600, free_tokens * (0.45 if name == "web_search" else 0.30)) * 2.2)
            messages.append({
                "role": "user",
                "content": f"[{name} result]: {json.dumps(observation)[:cap]}",
            })
            fresh_count += 1

    yield {
        "type": "agent_stopped",
        "reason": "max_iterations_reached",
        "partial_answer": (
            f"I wasn't able to fully complete this within {max_iterations} steps. "
            "Here's what I'd found so far — you can ask me to continue with a more specific follow-up."
        ),
    }
