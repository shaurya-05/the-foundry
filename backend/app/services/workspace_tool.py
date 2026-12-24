"""The founder's workspace as H3RO sees it, and the two changes it may make to it.

Reading is not a tool call: a compact snapshot goes into every turn. A small local model cannot be relied
on to choose a read tool, and without one it answers from chat memory and invents the rest. Counts and
day arithmetic are done here, in code, because the model gets them wrong.

Writing is two tools, task_create and task_update. Both are confirm-gated by the agent loop: `plan_*`
resolves exactly what would change (and refuses if the task is ambiguous), the founder approves that
sentence, then `apply` performs it.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Any, Optional

from app.db.cache import cache_invalidate_pattern
from app.db.postgres import get_pool
from app.services.agent_tools import ToolContext, ToolResult, ToolSpec, register_tool
from app.services.brief_signals import to_date, to_dt

DONE = ("completed", "done", "cancelled", "archived")
STATUSES = ("todo", "in_progress", "blocked", "completed")
STATUS_ALIASES = {"done": "completed", "complete": "completed", "finished": "completed", "in progress": "in_progress",
                  "doing": "in_progress", "started": "in_progress", "open": "todo", "to do": "todo"}
PRIORITIES = ("low", "medium", "high", "critical")
MAX_OPEN, MAX_DONE = 40, 8


async def load_snapshot(workspace_id: str, user_id: str) -> dict:
    pool = await get_pool()
    async with pool.acquire() as conn:
        tasks = [dict(r) for r in await conn.fetch(
            "SELECT id, title, status, priority, project_id, due_date, updated_at FROM tasks "
            "WHERE workspace_id=$1 ORDER BY updated_at DESC LIMIT 500", workspace_id)]
        projects = [dict(r) for r in await conn.fetch(
            "SELECT id, title, status FROM projects WHERE workspace_id=$1 ORDER BY created_at", workspace_id)]
        ventures = [dict(r) for r in await conn.fetch(
            "SELECT name, description FROM ventures WHERE workspace_id=$1 AND deleted_at IS NULL ORDER BY created_at",
            workspace_id)]
        watches = [dict(r) for r in await conn.fetch(
            "SELECT query, pending_notice FROM watches WHERE workspace_id=$1 AND user_id=$2 AND cancelled_at IS NULL",
            workspace_id, user_id)]
    return {"tasks": tasks, "projects": projects, "ventures": ventures, "watches": watches}


def _day(d: date) -> str:
    return f"{d.day} {d:%B %Y}"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _task_line(t: dict, today: date) -> str:
    bits = [(t.get("status") or "todo").replace("_", " "), f"{t.get('priority') or 'medium'} priority"]
    due = to_date(t.get("due_date"))
    if due:
        late = (today - due).days
        when = f"{_plural(late, 'day')} overdue" if late > 0 else "due today" if late == 0 else f"in {_plural(-late, 'day')}"
        bits.append(f"due {_day(due)} ({when})")
    changed = to_dt(t.get("updated_at"))
    if changed and t.get("status") == "blocked":
        bits.append(f"blocked for {_plural(max(0, (datetime.now(changed.tzinfo) - changed).days), 'day')}")
    return f'  - "{t.get("title")}": {", ".join(bits)}'


def _named(tasks: list[dict], note=lambda t: "") -> str:
    return "; ".join(f'"{t["title"]}"{note(t)}' for t in tasks[:12]) or "none"


def render_snapshot(snap: dict, today: date, max_open: int = MAX_OPEN) -> str:
    """Plain text, grouped by project. Every filter, count and date difference the model might be asked
    for is already done here."""
    tasks, projects = snap["tasks"], snap["projects"]
    open_ = [t for t in tasks if (t.get("status") or "todo") not in DONE]
    due_of = {str(t["id"]): to_date(t.get("due_date")) for t in open_}
    dated = sorted((t for t in open_ if due_of[str(t["id"])]), key=lambda t: due_of[str(t["id"])])
    overdue = [t for t in dated if due_of[str(t["id"])] < today]
    soon = [t for t in dated if 0 <= (due_of[str(t["id"])] - today).days <= 7]
    blocked = [t for t in open_ if t.get("status") == "blocked"]
    urgent = [t for t in open_ if t.get("priority") in ("high", "critical")]
    empty = [p["title"] for p in projects if not any(str(t.get("project_id")) == str(p["id"]) for t in tasks)]

    out = ["[WORKSPACE: the founder's real records, current as of this message]"]
    completed = sum(t.get("status") in ("completed", "done") for t in tasks)
    out.append(f"Total open tasks, counting those in no project: {len(open_)}.")
    out.append(f"Total completed tasks: {completed}.")
    out.append(f"Overdue, longest first ({len(overdue)}): " + _named(overdue, lambda t: f" {_plural((today - due_of[str(t['id'])]).days, 'day')} late"))
    out.append(f"Due in the next 7 days ({len(soon)}): " + _named(soon, lambda t: f" on {_day(due_of[str(t['id'])])}"))
    out.append(f"Blocked ({len(blocked)}): " + _named(blocked))
    doing = [t for t in open_ if t.get("status") == "in_progress"]
    out.append(f"In progress, being worked on now ({len(doing)}): " + _named(doing))
    out.append(f"High priority ({len(urgent)}): " + _named(urgent))
    out.append(f"All projects ({len(projects)}): " + (", ".join(f'"{p["title"]}"' for p in projects) or "none"))
    out.append("Projects with no tasks at all: " + (", ".join(f'"{t}"' for t in empty) or "none"))

    left = max_open
    groups = [(f'PROJECT "{p["title"]}"', [t for t in tasks if str(t.get("project_id")) == str(p["id"])]) for p in projects]
    known = {str(p["id"]) for p in projects}
    groups.append(("TASKS IN NO PROJECT", [t for t in tasks if str(t.get("project_id")) not in known]))
    for head, mine in groups:
        o = sorted((t for t in mine if (t.get("status") or "todo") not in DONE),
                   key=lambda t: (due_of.get(str(t["id"])) or date.max, t.get("status") != "in_progress"))
        done = [t for t in mine if t.get("status") in ("completed", "done")]
        if not mine:
            if head != "TASKS IN NO PROJECT":
                out.append(f"{head}: no tasks")
            continue
        out.append(f"{head}: {_plural(len(mine), 'task')} ({len(o)} open, {len(done)} completed)")
        shown = o[:max(0, left)]
        left -= len(shown)
        out += [_task_line(t, today) for t in shown]
        if len(o) > len(shown):
            out.append(f"  ({len(o) - len(shown)} more open, not listed)")
        if done:
            out.append("  completed: " + "; ".join(f'"{t["title"]}"' for t in done[:MAX_DONE]))
    out.append(f"Ventures, meaning businesses, not projects ({len(snap['ventures'])}): " + ("; ".join(
        f"{v['name']} = {v['description']}" if v.get("description") else v["name"] for v in snap["ventures"]) or "none"))
    if snap["watches"]:
        out.append("WATCHES:")
        out += [f"  - watching \"{w['query']}\": " + (f"latest finding: {w['pending_notice']}" if w.get("pending_notice")
                                                       else "nothing new") for w in snap["watches"]]
    return "\n".join(out)


def names_a_task(words: str, tasks: list[dict]) -> bool:
    """Does the sentence itself say which task? Two shared content words with a title is enough."""
    return any(len(_words(t["title"]) & _words(words)) >= 2 for t in tasks)


def resolve_that_one(args: dict, founder_words: str, last_answer: str, tasks: list[dict]) -> dict:
    """"Mark that one in progress": the task is the one H3RO just named, if it named exactly one."""
    pointed = re.search(r"\b(mark|update|change|move|close|push|tick|set|bump|cross) (it|that one|this one|that|this|that task|this task)\b",
                        founder_words, re.I)
    # "I sent the supplier order, mark it done": "it" is in this sentence, not in H3RO's last answer.
    if not pointed or names_a_task(founder_words, tasks):
        return args
    named = [t["title"] for t in tasks if t["title"].lower() in last_answer.lower()]
    if len(named) > 1:
        return {**args, "task": "", "ambiguous": named}
    return {**args, "task": named[0]} if named else args


_NOT_NAMES = {"monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday", "january", "february",
              "march", "april", "may", "june", "july", "august", "september", "october", "november", "december",
              "h3ro", "hero", "the", "and", "you"}


def unknown_names(question: str, known_text: str) -> list[str]:
    """Capitalised words in a question (not the first word of a sentence) that appear in no record. Asked
    "what did Priya say?", a small model invents a Priya; told the name is nowhere, it says so."""
    known = known_text.lower()
    found = re.findall(r"(?<=[a-z0-9,'] )([A-Z][a-z]{2,})\b", question or "")
    return [w for w in dict.fromkeys(found) if w.lower() not in known and w.lower() not in _NOT_NAMES]


_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def date_from_words(words: str, today: date) -> Optional[str]:
    """"Friday", "tomorrow", "in 3 days": worked out here, because the model gets the calendar wrong.
    A weekday means its next occurrence after today. None when the words name no relative day."""
    said = (words or "").lower()
    if re.search(r"\bday after tomorrow\b", said):
        return (today + timedelta(days=2)).isoformat()
    if re.search(r"\btomorrow\b", said):
        return (today + timedelta(days=1)).isoformat()
    if m := re.search(r"\bin (\d{1,3}) (day|week)s?\b", said):
        return (today + timedelta(days=int(m.group(1)) * (7 if m.group(2) == "week" else 1))).isoformat()
    if m := re.search(rf"\b(?:due|by|on|to|next|this|for|until) +(?:next +)?({'|'.join(_WEEKDAYS)})\b", said):
        return (today + timedelta(days=(_WEEKDAYS.index(m.group(1)) - today.weekday() - 1) % 7 + 1)).isoformat()
    if re.search(r"\bnext week\b", said):
        return (today + timedelta(days=7)).isoformat()
    if re.search(r"\b(?:due|by) today\b", said):
        return today.isoformat()
    return None


def only_what_was_asked(args: dict, founder_words: str) -> dict:
    """A small model likes to tidy up fields nobody mentioned. Keep a change only if the founder's words point at it."""
    said = founder_words.lower()
    evidence = {
        "status": r"done|complete|finish|tick|cross|block|progress|start|reopen|to.?do|close|sent|shipped|status",
        "priority": r"priority|urgent|important|high|low|critical|bump|raise|lower",
        "due_date": r"due|date|move|push|reschedul|postpone|delay|tomorrow|today|week|month|day|\d",
    }
    return {k: v for k, v in args.items() if k not in evidence or re.search(evidence[k], said)}


# ─── Changes ────────────────────────────────────────────────────────────────

def _words(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", (s or "").lower()) if w not in {"the", "a", "an", "task", "to", "for", "of", "my"}}


def match_one(query: str, rows: list[dict]) -> tuple[Optional[dict], list[str]]:
    """The one row the founder meant, or None with the candidates. Never guesses between two."""
    q = (query or "").strip().strip("\"'").lower()
    if not q:
        return None, []
    for test in (lambda r: r["title"].lower() == q, lambda r: q in r["title"].lower()):
        hits = [r for r in rows if test(r)]
        if len(hits) == 1:
            return hits[0], []
    want = _words(q)
    scored = sorted(((len(want & _words(r["title"])) / max(1, len(want)), r) for r in rows), key=lambda x: -x[0])
    if scored and scored[0][0] >= 0.5 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
        return scored[0][1], []
    return None, [r["title"] for s, r in scored[:4] if s > 0]


def _date_arg(value: Any) -> Optional[str]:
    d = to_date(str(value).strip()) if value not in (None, "", "none", "null") else None
    return d.isoformat() if d else None


async def plan_create(args: dict, ctx: ToolContext) -> tuple[bool, str, dict]:
    title = str(args.get("title") or "").strip().strip("\"'")
    if not title:
        return False, "a task needs a title", {}
    title = title[0].upper() + title[1:]
    priority = str(args.get("priority") or "medium").lower()
    change = {"title": title, "priority": priority if priority in PRIORITIES else "medium",
              "due_date": _date_arg(args.get("due_date")), "project_id": None}
    where = ""
    if args.get("project"):
        snap = await load_snapshot(ctx.workspace_id, ctx.user_id)
        hit, near = match_one(str(args["project"]), snap["projects"])
        if not hit:
            return False, f"no single project matches {args['project']!r}. Projects: {[p['title'] for p in snap['projects']]}", {}
        change["project_id"], where = str(hit["id"]), f' to "{hit["title"]}"'
    due = f", due {_day(to_date(change['due_date']))}" if change["due_date"] else ""
    return True, f'Add the task "{title}"{where}{due}', change


async def plan_update(args: dict, ctx: ToolContext) -> tuple[bool, str, dict]:
    if args.get("ambiguous"):
        return False, "Which one do you mean: " + " or ".join(f'"{t}"' for t in args["ambiguous"][:3]) + "?", {"ask": True}
    snap = await load_snapshot(ctx.workspace_id, ctx.user_id)
    hit, near = match_one(str(args.get("task") or ""), snap["tasks"])
    if not hit:
        return False, (f"which task? Possible matches: {near}" if near else f"no task matches {args.get('task')!r}"), {}
    change: dict[str, Any] = {}
    said = []
    if args.get("status"):
        s = str(args["status"]).lower().strip()
        s = STATUS_ALIASES.get(s, s)
        if s not in STATUSES:
            return False, f"status must be one of {STATUSES}", {}
        if s != hit.get("status"):
            change["status"] = s
            said.append(f"mark it {s.replace('_', ' ')}")
    if args.get("due_date"):
        d = _date_arg(args["due_date"])
        if not d:
            return False, "due_date must be YYYY-MM-DD", {}
        if d != str(hit.get("due_date") or "")[:10]:
            change["due_date"] = d
            said.append(f"set its due date to {_day(to_date(d))}")
    if args.get("priority"):
        p = str(args["priority"]).lower()
        if p in PRIORITIES and p != hit.get("priority"):
            change["priority"] = p
            said.append(f"set {p} priority")
    if not change:
        return False, f'"{hit["title"]}" already looks like that; nothing to change', {}
    return True, f'Update "{hit["title"]}": ' + ", ".join(said), {"id": str(hit["id"]), "title": hit["title"], "set": change}


async def _log_activity(conn, ctx: ToolContext, kind: str, title: str, ref: str) -> None:
    await conn.execute(
        "INSERT INTO activity_events (workspace_id, user_id, type, title, entity_type, entity_id) "
        "VALUES ($1, $2, $3, $4, 'task', $5)", ctx.workspace_id, ctx.user_id, kind, title, ref)


def _db_due(conn, iso: Optional[str]):
    """asyncpg wants a date object for a DATE column; the SQLite shim stores ISO text."""
    if not iso:
        return None
    return date.fromisoformat(iso) if getattr(conn, "transaction", None) is not None else iso


async def apply_create(change: dict, ctx: ToolContext) -> ToolResult:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "INSERT INTO tasks (workspace_id, user_id, title, status, priority, project_id, due_date, source) "
            "VALUES ($1, $2, $3, 'todo', $4, $5, $6, 'h3ro') RETURNING id",
            ctx.workspace_id, ctx.user_id, change["title"], change["priority"], change["project_id"],
            _db_due(conn, change["due_date"]))
        await _log_activity(conn, ctx, "task_created", f"Task added: {change['title']}", str(row["id"]))
    await cache_invalidate_pattern(f"tasks_list:{ctx.workspace_id}:*")
    return ToolResult(success=True, content={"created": change["title"], "id": str(row["id"])})


async def apply_update(change: dict, ctx: ToolContext) -> ToolResult:
    sets, values = ["updated_at=NOW()"], [change["id"], ctx.workspace_id]
    pool = await get_pool()
    async with pool.acquire() as conn:
        for column in ("status", "due_date", "priority"):  # fixed list: never a model-supplied column name
            if column in change["set"]:
                value = change["set"][column]
                values.append(_db_due(conn, value) if column == "due_date" else value)
                sets.append(f"{column}=${len(values)}")
        await conn.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE id=$1 AND workspace_id=$2", *values)
        if change["set"].get("status") == "completed":
            await _log_activity(conn, ctx, "task_completed", f"Task done: {change['title']}", change["id"])
    await cache_invalidate_pattern(f"tasks_list:{ctx.workspace_id}:*")
    return ToolResult(success=True, content={"updated": change["title"], **change["set"]})


PLANNERS = {"task_create": (plan_create, apply_create), "task_update": (plan_update, apply_update)}


def _executor(name: str):
    async def run(args: dict, ctx: ToolContext) -> ToolResult:
        plan, apply = PLANNERS[name]
        ok, message, change = await plan(args, ctx)
        return await apply(change, ctx) if ok else ToolResult(success=False, error=message)
    return run


register_tool(ToolSpec(
    name="task_create",
    description="Add a task. Use when the founder asks to add, create or be reminded of a to-do. The founder confirms before it is saved.",
    kind="sync",
    input_schema={"type": "object", "properties": {
        "title": {"type": "string"},
        "project": {"type": "string", "description": "Project title from the workspace, if they named one"},
        "due_date": {"type": "string", "description": "YYYY-MM-DD"},
        "priority": {"type": "string", "enum": list(PRIORITIES)},
    }, "required": ["title"]},
    execute=_executor("task_create"),
))

register_tool(ToolSpec(
    name="task_update",
    description="Change an existing task: mark it done/blocked/in progress, move its due date, or change priority. The founder confirms before it is saved.",
    kind="sync",
    input_schema={"type": "object", "properties": {
        "task": {"type": "string", "description": "The task title from the workspace"},
        "status": {"type": "string", "enum": list(STATUSES)},
        "due_date": {"type": "string", "description": "YYYY-MM-DD"},
        "priority": {"type": "string", "enum": list(PRIORITIES)},
    }, "required": ["task"]},
    execute=_executor("task_update"),
))
