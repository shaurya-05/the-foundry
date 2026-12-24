"""The daily brief: generate it, keep it for the day, record what the founder does with it.

Owned by Workspace Domain. It reads that service's own tables (tasks, projects, watches,
activity) directly and reaches memory only through the Memory & Knowledge facade, so it
adds no cross-service table access. The model, when used, is one optional pass on top of a
deterministic brief (see brief_compose).
"""
from __future__ import annotations

import json
import os
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

import structlog

from app.db.postgres import get_pool
from app.services import brief_git, brief_signals
from app.services.brief_compose import build_deterministic, polish_with_llm, render_speech
from app.services.brief_signals import Signal, to_dt

log = structlog.get_logger()

EVENT_TYPES = ("viewed", "item_opened", "task_created", "dismissed", "listened", "refreshed")
REFRESH_MIN_AGE_S = 60
MAX_REPOS = brief_git.MAX_REPOS


def _llm_enabled(explicit: Optional[bool]) -> bool:
    """OFF by default. Measured on the same signals: the model's actions were safe (every one passed
    the validator) and 93-95% specific, but not better than the rules, its headlines were worse in
    every run, and it costs 2-4 seconds a brief. A brief whose every line can be checked is the
    product, so the rule-based brief is the default and the model pass is opt-in (BRIEF_USE_LLM=1)."""
    if explicit is not None:
        return explicit
    return os.getenv("BRIEF_USE_LLM", "0").strip().lower() in ("1", "true", "yes", "on")


def _db_date(conn, d: date):
    """asyncpg wants a date object for a DATE column; the SQLite shim stores ISO text."""
    return d if getattr(conn, "transaction", None) is not None else d.isoformat()


def _db_ts(conn, dt: datetime):
    """One clock. created_at is stamped from the `now` the caller supplied, never from the database's
    NOW(), so age checks and stored times can never disagree (and a test can freeze time)."""
    dt = dt.astimezone(timezone.utc)
    return dt if getattr(conn, "transaction", None) is not None else dt.strftime("%Y-%m-%d %H:%M:%S")


def _payload(raw: Any) -> dict:
    return raw if isinstance(raw, dict) else json.loads(raw)


def _brief_date(now: datetime, local_date: Optional[str]) -> date:
    """The client's calendar day when it is plausible (within one day of UTC), else UTC's."""
    if local_date:
        try:
            d = date.fromisoformat(local_date)
            if abs((d - now.date()).days) <= 1:
                return d
        except ValueError:
            pass
    return now.date()


def _provider() -> Any:
    try:
        from app.services import model_gateway
        return model_gateway.get_provider("FACTUAL") if model_gateway.tier_configured("FACTUAL") else None
    except Exception:
        return None


async def get_sources(workspace_id: str, user_id: str) -> dict:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT repos FROM brief_sources WHERE workspace_id=$1 AND user_id=$2", workspace_id, user_id)
    repos = []
    if row and row["repos"] is not None:
        raw = row["repos"]
        repos = raw if isinstance(raw, list) else json.loads(raw)
    return {"repos": repos, "local_repos_enabled": brief_git.local_repos_enabled(),
            "env_repos": brief_git.configured_repos(None)}


async def set_sources(workspace_id: str, user_id: str, repos: list[str], *,
                      now: Optional[datetime] = None) -> dict:
    """Save the repo folders. Each must exist and be a git repo on the machine running H3RO."""
    if not brief_git.local_repos_enabled():
        raise PermissionError("Local repositories are only available in the desktop app.")
    clean, seen = [], set()
    for p in repos[:MAX_REPOS]:
        p = (p or "").strip()
        if not p:
            continue
        absolute = os.path.abspath(p)
        if not brief_git.is_git_repo(absolute):
            raise ValueError(f"Not a git repository on this machine: {p}")
        key = os.path.normcase(absolute)
        if key not in seen:
            seen.add(key)
            clean.append(absolute)
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO brief_sources (workspace_id, user_id, repos, updated_at) VALUES ($1, $2, $3::jsonb, $4) "
            "ON CONFLICT (workspace_id, user_id) DO UPDATE SET repos=EXCLUDED.repos, updated_at=EXCLUDED.updated_at",
            workspace_id, user_id, json.dumps(clean), _db_ts(conn, now or datetime.now(timezone.utc)))
    return await get_sources(workspace_id, user_id)


async def collect_signals(workspace_id: str, user_id: str, now: datetime) -> tuple[list[Signal], dict]:
    """Every signal the brief can be made from, and what was and was not read. Public so the
    evaluation scripts can study composition without reaching into private internals."""
    from app.services import memory_knowledge          # facade: never agent_memory directly

    pool = await get_pool()
    async with pool.acquire() as conn:
        signals, facts = await brief_signals.gather_workspace_signals(conn, workspace_id, user_id, now)
    sources = await get_sources(workspace_id, user_id)
    repo_paths = brief_git.configured_repos({"brief": {"repos": sources["repos"]}})
    repo_signals, unreadable = await brief_git.collect_repo_signals(repo_paths, now)

    try:
        memory = await memory_knowledge.read_memory_entries(workspace_id, user_id)
    except Exception as e:                              # a memory failure must not fail the brief
        log.warning("brief_memory_unavailable", error=str(e)[:160])
        memory = []
    all_signals: list[Signal] = signals + repo_signals + brief_signals.signals_from_memory(memory, now)

    read_names = [os.path.basename(os.path.abspath(p)) for p in repo_paths
                  if os.path.basename(os.path.abspath(p)) not in unreadable]
    counted = [f"{facts['tasks']} tasks", f"{facts['projects']} projects", f"{len(memory)} memories",
               f"{facts['watches']} watches"] + ([f"{len(read_names)} repos"] if read_names else [])
    not_connected = []
    if not repo_paths:
        not_connected.append("Git repositories: none chosen" if sources["local_repos_enabled"]
                             else "Git repositories: desktop app only")
    not_connected.append("GitHub, Notion, calendar: not connected yet")
    coverage = {"sources": counted, "not_connected": not_connected, "repos_read": read_names,
                "repos_unreadable": unreadable, "local_repos_enabled": sources["local_repos_enabled"],
                "counts": {"signals": len(all_signals), **facts, "memories": len(memory)}}

    return all_signals, coverage


async def _generate(workspace_id: str, user_id: str, now: datetime, use_llm: bool) -> tuple[dict, int]:
    all_signals, coverage = await collect_signals(workspace_id, user_id, now)
    brief = build_deterministic(all_signals, now=now, coverage=coverage)
    if use_llm:
        polished = await polish_with_llm(brief, all_signals, _provider())
        if polished:
            brief = polished
    return brief, len(all_signals)


def _public(row_id: str, brief_date: str, created_at: Any, brief: dict, *, throttled: bool = False) -> dict:
    out = dict(brief)
    out.update({"id": str(row_id), "brief_date": brief_date,
                "created_at": (to_dt(created_at) or datetime.now(timezone.utc)).isoformat(),
                "speech": render_speech(brief), "throttled": throttled})
    return out


async def _tasks_changed_since(pool, workspace_id: str, created_at: Any, now: datetime) -> bool:
    """Has any task been added or edited since this brief was written?"""
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT max(updated_at) AS changed FROM tasks WHERE workspace_id=$1", workspace_id)
    changed, made = to_dt(row["changed"]) if row else None, to_dt(created_at)
    return bool(changed and made and changed > made and changed <= now + timedelta(minutes=5))


async def get_or_create_brief(workspace_id: str, user_id: str, *, refresh: bool = False,
                              use_llm: Optional[bool] = None, now: Optional[datetime] = None,
                              local_date: Optional[str] = None) -> dict:
    now = now or datetime.now(timezone.utc)
    day = _brief_date(now, local_date)
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, payload, created_at FROM brief_runs WHERE workspace_id=$1 AND user_id=$2 AND brief_date=$3",
            workspace_id, user_id, _db_date(conn, day))
    if row:
        age = (now - (to_dt(row["created_at"]) or now)).total_seconds()
        if not refresh and await _tasks_changed_since(pool, workspace_id, row["created_at"], now):
            refresh, age = True, REFRESH_MIN_AGE_S  # a brief that still asks for finished work is wrong, not cached
        if not refresh:
            return _public(row["id"], day.isoformat(), row["created_at"], _payload(row["payload"]))
        if age < REFRESH_MIN_AGE_S:
            # The throttle protects against hammering, not against the user changing what the brief reads:
            # choosing a repo and then seeing a brief that ignores it would feel broken.
            async with pool.acquire() as conn:
                src = await conn.fetchrow(
                    "SELECT updated_at FROM brief_sources WHERE workspace_id=$1 AND user_id=$2", workspace_id, user_id)
            changed = bool(src and (to_dt(src["updated_at"]) or now) > (to_dt(row["created_at"]) or now))
            if not changed:
                return _public(row["id"], day.isoformat(), row["created_at"], _payload(row["payload"]), throttled=True)

    t0 = time.monotonic()
    brief, n_signals = await _generate(workspace_id, user_id, now, _llm_enabled(use_llm))
    ms = int((time.monotonic() - t0) * 1000)
    async with pool.acquire() as conn:
        saved = await conn.fetchrow(
            "INSERT INTO brief_runs (workspace_id, user_id, brief_date, source, payload, signal_count, generation_ms, created_at) "
            "VALUES ($1, $2, $3, $4, $5::jsonb, $6, $7, $8) "
            "ON CONFLICT (workspace_id, user_id, brief_date) DO UPDATE SET source=EXCLUDED.source, "
            "payload=EXCLUDED.payload, signal_count=EXCLUDED.signal_count, generation_ms=EXCLUDED.generation_ms, "
            "created_at=EXCLUDED.created_at RETURNING id, created_at",
            workspace_id, user_id, _db_date(conn, day),
            "llm" if brief.get("generated_by") == "llm" else "deterministic",
            json.dumps(brief), n_signals, ms, _db_ts(conn, now))
    log.info("brief_generated", source=brief.get("generated_by"), signals=n_signals, ms=ms, refresh=refresh)
    return _public(saved["id"], day.isoformat(), saved["created_at"], brief)


async def _owned_brief(conn, workspace_id: str, user_id: str, brief_id: str) -> Optional[dict]:
    row = await conn.fetchrow(
        "SELECT id, payload FROM brief_runs WHERE id=$1 AND workspace_id=$2 AND user_id=$3",
        brief_id, workspace_id, user_id)
    return {"id": str(row["id"]), "payload": _payload(row["payload"])} if row else None


async def record_event(workspace_id: str, user_id: str, brief_id: str, event_type: str,
                       item_id: Optional[str] = None) -> bool:
    """False if the brief is not this user's (they get a 404, never a hint it exists)."""
    if event_type not in EVENT_TYPES:
        raise ValueError(f"event_type must be one of {EVENT_TYPES}")
    pool = await get_pool()
    async with pool.acquire() as conn:
        if not await _owned_brief(conn, workspace_id, user_id, brief_id):
            return False
        await conn.execute(
            "INSERT INTO brief_events (brief_id, workspace_id, user_id, event_type, item_id) VALUES ($1, $2, $3, $4, $5)",
            brief_id, workspace_id, user_id, event_type, (item_id or None))
    return True


def _find_action(payload: dict, item_id: str) -> Optional[dict]:
    for a in payload.get("next_actions", []):
        if item_id in (a.get("id"), *a.get("signal_ids", [])) and a.get("action"):
            return a["action"]
    for sec in payload.get("sections", []):
        for it in sec.get("items", []):
            if it.get("id") == item_id and it.get("action"):
                return it["action"]
    return None


async def create_task_from_item(workspace_id: str, user_id: str, brief_id: str, item_id: str) -> Optional[dict]:
    """Turn a brief item's suggested action into a real task. None if the brief or item is not found
    or the item has no task to create."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        brief = await _owned_brief(conn, workspace_id, user_id, brief_id)
        action = _find_action(brief["payload"], item_id) if brief else None
        if not action or action.get("type") != "create_task":
            return None
        title = str(action["title"])[:300]
        row = await conn.fetchrow(
            "INSERT INTO tasks (workspace_id, user_id, title, status, priority, source) "
            "VALUES ($1, $2, $3, 'todo', $4, 'brief') RETURNING id, title, status, priority",
            workspace_id, user_id, title, action.get("priority") or "medium")
        await conn.execute(
            "INSERT INTO activity_events (workspace_id, user_id, type, title, entity_type, entity_id) "
            "VALUES ($1, $2, 'task_created', $3, 'task', $4)",
            workspace_id, user_id, f"Task added from your brief: {title}", str(row["id"]))
        await conn.execute(
            "INSERT INTO brief_events (brief_id, workspace_id, user_id, event_type, item_id) "
            "VALUES ($1, $2, $3, 'task_created', $4)", brief_id, workspace_id, user_id, item_id)
    try:
        from app.db.cache import cache_invalidate_pattern
        await cache_invalidate_pattern(f"tasks_list:{workspace_id}:*")
    except Exception:
        pass                                            # a cold cache is not a failed task
    return {"id": str(row["id"]), "title": row["title"], "status": row["status"], "priority": row["priority"]}
