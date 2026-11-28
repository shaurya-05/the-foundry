"""Signals: the facts a daily brief is made of.

A signal is one specific, checkable statement about the founder's work ("Overdue:
'Ship pricing page', due 2026-11-20, 7 days ago"), with a score for ranking and the
evidence it came from. Signals are computed from real rows by plain code, never by a
model. Everything the brief later says traces back to one of these, which is what lets
it show its work and what lets a validator reject a model that invents a number.

The builders are pure functions over normalised rows so each rule can be tested against
a known answer without a database. `gather_workspace_signals` is the only function here
that touches storage, and it uses portable SQL plus Python filtering so it behaves
identically on Postgres and on the desktop's SQLite (which returns text where Postgres
returns dates, and naive timestamps where Postgres returns aware ones).

Scores are PRIORS that order the page, not measurements. They are written down here so
they can be argued with:
    overdue task            70..94   (rises with days overdue)
    watch finding           75
    stale repo              66 (14d) / 78 (30d)
    no activity             50..75   (rises with days)
    blocked task            65
    no completed task, 14d  58
    unmerged branches       55..80
    idle tasks (grouped)    36..60   (capped so one big pile never outranks a real deadline)
    empty project           35
    uncommitted changes     45
    progress / momentum     28-30    (information, not a call to action)
    memory                  20       (context)
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Optional

STALE_DAYS = 14
DONE_STATES = frozenset({"completed", "done"})
BLOCKED = "blocked"
_NUM = re.compile(r"\d+(?:\.\d+)?")


# ─── Normalisation ───────────────────────────────────────────────────────────
def to_dt(x: Any) -> Optional[datetime]:
    """datetime | date | ISO string -> aware UTC datetime. Naive means UTC (SQLite stores UTC)."""
    if x is None or x == "":
        return None
    if isinstance(x, datetime):
        dt = x
    elif isinstance(x, date):
        dt = datetime(x.year, x.month, x.day)
    else:
        try:
            dt = datetime.fromisoformat(str(x).replace("Z", "+00:00"))
        except ValueError:
            return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def to_date(x: Any) -> Optional[date]:
    dt = to_dt(x)
    return dt.date() if dt else None


def plural(n: int, one: str, many: Optional[str] = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def ago(days: int) -> str:
    return "today" if days <= 0 else "1 day ago" if days == 1 else f"{days} days ago"


@dataclass
class Signal:
    id: str                       # stable across runs: events and de-duplication key on it
    kind: str
    score: float
    severity: str                 # high | medium | low | info
    title: str                    # one specific line; every number in it is a fact from `evidence`
    detail: str = ""
    label: str = ""               # the project / repo it belongs to
    evidence: list[dict] = field(default_factory=list)   # [{"label": "task", "ref": "<id>"}]
    action: Optional[dict] = None  # {"type": "create_task", "title": ..., "priority": ...} | None
    next_text: str = ""           # imperative form for the "do next" list
    next_why: str = ""

    def numbers(self) -> set[str]:
        blob = " ".join([self.title, self.detail, self.next_text, self.next_why] +
                        [str(e.get("ref", "")) + " " + str(e.get("label", "")) for e in self.evidence])
        return set(_NUM.findall(blob))

    def public(self) -> dict:
        return {"id": self.id, "kind": self.kind, "severity": self.severity, "text": self.title,
                "detail": self.detail, "label": self.label, "evidence": self.evidence,
                "action": self.action}


def ev(label: str, ref: Any, title: str = "", detail: str = "") -> dict:
    """One piece of evidence. `ref` is the stable id; `title`/`detail` are what a person reads.

    A receipt that says 'project: 59f4a9fa' proves nothing to a human; one that says the task's title,
    its due date and its project does. The extra keys are display-only: the grounding validator
    checks `ref`/`label`, so this can only make the page clearer, never let a model say more.
    """
    d = {"label": label, "ref": str(ref)}
    if title:
        d["title"] = title
    if detail:
        d["detail"] = detail
    return d


def _in(name: str) -> str:
    return f" · {name}" if name else ""


def severity_for(score: float) -> str:
    return "high" if score >= 75 else "medium" if score >= 50 else "low" if score >= 33 else "info"


# ─── Task rules ──────────────────────────────────────────────────────────────
def _task(t: dict) -> dict:
    return {"id": str(t["id"]), "title": (t.get("title") or "(untitled)").strip(),
            "status": (t.get("status") or "todo").strip().lower(),
            "priority": (t.get("priority") or "medium").lower(),
            "project_id": str(t["project_id"]) if t.get("project_id") else None,
            "due": to_date(t.get("due_date")),
            "updated": to_dt(t.get("updated_at")) or to_dt(t.get("created_at"))}


def signals_from_tasks(tasks: Iterable[dict], projects: dict[str, str], now: datetime) -> list[Signal]:
    today = now.date()
    rows = [_task(t) for t in tasks]
    open_rows = [t for t in rows if t["status"] not in DONE_STATES]
    out: list[Signal] = []

    overdue = [t for t in open_rows if t["due"] and t["due"] < today and t["status"] != BLOCKED]
    overdue.sort(key=lambda t: t["due"])
    for t in overdue[:5]:
        days = (today - t["due"]).days
        score = 70 + min(days, 30) * 0.8 + (5 if t["priority"] == "high" else 0)
        out.append(Signal(
            id=f"task_overdue:{t['id']}", kind="task_overdue", score=score, severity="high",
            title=f'Overdue: "{t["title"]}" was due {t["due"].isoformat()} ({plural(days, "day")} ago)',
            label=projects.get(t["project_id"] or "", ""),
            evidence=[ev("task", t["id"], t["title"], f'due {t["due"].isoformat()} · {t["status"]} · {t["priority"]} priority'
                                                  + _in(projects.get(t["project_id"] or "", "")))],
            next_text=f'Finish or re-date "{t["title"]}"',
            next_why=f"{plural(days, 'day')} overdue"))

    blocked = sorted((t for t in open_rows if t["status"] == BLOCKED), key=lambda t: t["updated"] or now)
    for t in blocked[:3]:
        days = max(0, (now - (t["updated"] or now)).days)
        out.append(Signal(
            id=f"task_blocked:{t['id']}", kind="task_blocked", score=65, severity="medium",
            title=f'Blocked for {plural(days, "day")}: "{t["title"]}"',
            label=projects.get(t["project_id"] or "", ""),
            evidence=[ev("task", t["id"], t["title"], f'blocked · last updated {(t["updated"] or now).date().isoformat()} · '
                                                  f'{t["priority"]} priority' + _in(projects.get(t["project_id"] or "", "")))],
            next_text=f'Unblock "{t["title"]}"', next_why=f"Blocked for {plural(days, 'day')}"))

    # Idle tasks are grouped per project: 184 individual lines would bury everything else.
    flagged = {t["id"] for t in overdue} | {t["id"] for t in blocked}
    cutoff = now - timedelta(days=STALE_DAYS)
    groups: dict[Optional[str], list[dict]] = {}
    for t in open_rows:
        if t["id"] in flagged or t["status"] == BLOCKED:
            continue
        if t["updated"] and t["updated"] < cutoff:
            groups.setdefault(t["project_id"], []).append(t)
    for pid, ts in sorted(groups.items(), key=lambda kv: -len(kv[1]))[:3]:
        oldest = max((now - t["updated"]).days for t in ts)
        name = projects.get(pid or "", "") if pid else ""
        where = f"in {name}" if name else "with no project"
        score = min(60.0, 36 + min(len(ts), 40) * 0.5 + min(oldest, 120) * 0.1)
        n = len(ts)
        verb = "hasn't" if n == 1 else "haven't"
        out.append(Signal(
            id=f"task_stale:{pid or 'none'}", kind="task_stale", score=score,
            severity="medium" if n >= 10 else "low",
            title=f"{plural(n, 'task')} {where} {verb} moved in {STALE_DAYS}+ days (oldest: {plural(oldest, 'day')})",
            label=name,
            evidence=[ev("task", t["id"], t["title"], f'last moved {t["updated"].date().isoformat()} · {t["status"]}' + _in(name))
                      for t in sorted(ts, key=lambda x: x["updated"])[:3]],
            action={"type": "create_task", "priority": "medium",
                    "title": f"Triage the {plural(n, 'idle task')} {where}: close, defer or schedule each"},
            next_text=f"Triage the {plural(n, 'idle task')} {where}",
            next_why=f"The oldest hasn't moved in {plural(oldest, 'day')}"))

    done_7 = sum(1 for t in rows if t["status"] in DONE_STATES and t["updated"] and now - t["updated"] <= timedelta(days=7))
    done_14 = sum(1 for t in rows if t["status"] in DONE_STATES and t["updated"] and now - t["updated"] <= timedelta(days=14))
    done_prev = done_14 - done_7
    if done_7 or done_prev:
        out.append(Signal(
            id="progress:tasks", kind="progress", score=30, severity="info",
            title=f"Completed {plural(done_7, 'task')} in the last 7 days ({done_prev} the week before)",
            evidence=[{"label": "tasks", "ref": "completed"}]))
    elif len(open_rows) >= 10:
        out.append(Signal(
            id="no_progress:tasks", kind="no_progress", score=58, severity="medium",
            title=f"No task has been completed in the last 14 days ({len(open_rows)} are open)",
            evidence=[{"label": "tasks", "ref": "open"}],
            next_text="Finish one task today: pick the smallest open one",
            next_why=f"Nothing completed in 14 days, {len(open_rows)} open"))
    return out


def signals_from_projects(projects: Iterable[dict], tasks: Iterable[dict]) -> list[Signal]:
    has_tasks = {str(t["project_id"]) for t in tasks if t.get("project_id")}
    out = []
    for p in projects:
        if (p.get("status") or "active") != "active" or str(p["id"]) in has_tasks:
            continue
        title = (p.get("title") or "(untitled)").strip()
        out.append(Signal(
            id=f"project_empty:{p['id']}", kind="project_empty", score=35, severity="low",
            title=f'"{title}" is active but has no tasks', label=title,
            evidence=[ev("project", p["id"], title, "active · 0 tasks")],
            action={"type": "create_task", "priority": "medium", "title": f'Break "{title}" into its first three tasks'},
            next_text=f'Break "{title}" into its first three tasks', next_why="Active project with no tasks"))
    return out[:3]


def signals_from_watches(watches: Iterable[dict]) -> list[Signal]:
    out = []
    for w in watches:
        notice = (w.get("pending_notice") or "").strip()
        if not notice:
            continue
        q = (w.get("query") or "").strip()
        out.append(Signal(
            id=f"watch_notice:{w['id']}", kind="watch_notice", score=75, severity="high",
            title=f'Watch "{q}": {notice[:160]}', evidence=[ev("watch", w["id"], f'Watch: {q}', notice[:300])],
            next_text=f'Read the new finding on "{q}"', next_why="A watch you set found something new"))
    return out[:3]


def signal_from_activity(last_activity: Any, now: datetime) -> list[Signal]:
    dt = to_dt(last_activity)
    if not dt:
        return []
    days = (now - dt).days
    if days < 7:
        return []
    score = min(75.0, 50 + days * 0.3)
    return [Signal(
        id="activity_gap", kind="activity_gap", score=score, severity=severity_for(score),
        title=f"Nothing has happened in this workspace for {plural(days, 'day')} (last: {dt.date().isoformat()})",
        evidence=[{"label": "activity", "ref": dt.date().isoformat()}],
        next_text="Pick the one thing that unblocks the most, and do it first",
        next_why=f"No activity for {plural(days, 'day')}")]


def signals_from_memory(entries: Iterable[dict], now: datetime, limit: int = 3) -> list[Signal]:
    label = {"user_stated": "you said", "agent_inferred": "I inferred", "conversation_digest": "from a chat"}
    recent = []
    for e in entries:
        dt = to_dt(e.get("created_at"))
        if dt and now - dt <= timedelta(days=14) and (e.get("text") or "").strip():
            recent.append((dt, e))
    recent.sort(key=lambda x: x[0], reverse=True)
    out = []
    for dt, e in recent[:limit]:
        text = " ".join(str(e["text"]).split())
        days = (now - dt).days
        out.append(Signal(
            id="memory:" + hashlib.sha1(text.encode()).hexdigest()[:10], kind="memory", score=20, severity="info",
            title=f'Remembered ({label.get(e.get("source"), "note")}, {ago(days)}): "{text[:140]}"',
            evidence=[ev("memory", e.get("source", "note"), "Saved memory", f'{text[:200]} · saved {dt.date().isoformat()}')]))
    return out


# ─── Storage ─────────────────────────────────────────────────────────────────
async def gather_workspace_signals(conn, workspace_id: str, user_id: str, now: datetime) -> tuple[list[Signal], dict]:
    """Everything Workspace Domain can say. Portable SQL; the filtering is in Python on purpose."""
    tasks = [dict(r) for r in await conn.fetch(
        "SELECT id, title, status, priority, project_id, due_date, created_at, updated_at "
        "FROM tasks WHERE workspace_id=$1 ORDER BY updated_at DESC LIMIT 3000", workspace_id)]
    projects = [dict(r) for r in await conn.fetch(
        "SELECT id, title, status FROM projects WHERE workspace_id=$1", workspace_id)]
    watches = [dict(r) for r in await conn.fetch(
        "SELECT id, query, pending_notice FROM watches WHERE workspace_id=$1 AND user_id=$2", workspace_id, user_id)]
    last = await conn.fetchrow("SELECT max(created_at) AS m FROM activity_events WHERE workspace_id=$1", workspace_id)
    ventures = await conn.fetchrow(
        "SELECT count(*) AS n FROM ventures WHERE workspace_id=$1 AND deleted_at IS NULL", workspace_id)

    names = {str(p["id"]): (p.get("title") or "").strip() for p in projects}
    signals = (signals_from_tasks(tasks, names, now) + signals_from_projects(projects, tasks) +
               signals_from_watches(watches) + signal_from_activity(last["m"] if last else None, now))
    facts = {"tasks": len(tasks), "projects": len(projects), "watches": len(watches),
             "ventures": int(ventures["n"]) if ventures else 0}
    return signals, facts
