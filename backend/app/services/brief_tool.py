"""daily_brief: lets H3RO answer "what should I focus on?" from the founder's real work.

Importing this module registers the tool into TOOL_REGISTRY as a side effect, like
memory_tool and watch_tool. It returns the stored brief for today, or builds the
deterministic one (no nested model call: the agent loop is already inside a model turn).
The point of the tool is that the answer to "what should I focus on?" is grounded in rows
and repos, not improvised.
"""
from app.services import brief_service
from app.services.agent_tools import ToolContext, ToolResult, ToolSpec, register_tool


async def _daily_brief_execute(args: dict, ctx: ToolContext) -> ToolResult:
    try:
        b = await brief_service.get_or_create_brief(ctx.workspace_id, ctx.user_id, use_llm=False)
    except Exception as e:
        return ToolResult(success=False, error=f"could not build the brief: {str(e)[:160]}")
    needs = next((s for s in b.get("sections", []) if s.get("key") == "needs"), {"items": []})["items"]
    return ToolResult(success=True, content={
        "date": b.get("brief_date"),
        "headline": b.get("headline"),
        "do_next": [{"text": a["text"], "why": a.get("why", "")} for a in b.get("next_actions", [])],
        "needs_you": [i["text"] for i in needs[:6]],
        "setup": [s["text"] for s in b.get("setup", [])],
        "based_on": b.get("coverage", {}).get("sources", []),
        "not_connected": b.get("coverage", {}).get("not_connected", []),
        "note": "Every item comes from the founder's own tasks, repos, memory and watches. "
                "Say what it is based on; do not add facts that are not here.",
    })


DAILY_BRIEF_TOOL = ToolSpec(
    name="daily_brief",
    description=(
        "Get the founder's brief for today: what needs them, what is moving, and the top things to do "
        "next, grounded in their real tasks, repos, memory and watches. Call this FIRST when they ask what "
        "to focus on, what changed, what is at risk, or for a morning or weekly briefing."
    ),
    kind="sync",
    input_schema={"type": "object", "properties": {}},
    execute=_daily_brief_execute,
)

register_tool(DAILY_BRIEF_TOOL)
