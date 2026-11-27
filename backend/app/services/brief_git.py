"""Local git source for the daily brief: what changed in the repos on THIS machine.

No account, no OAuth app, no network. It reads `git` metadata from folders the user
configured, so it works offline and the data never leaves the machine. That is the
local-first position made concrete, and it is the one connector that needs nothing from
anyone else.

Safety, because this runs `git` against paths:
  - only paths the user configured (or the operator put in BRIEF_GIT_REPOS) are read;
  - the feature is OFF unless ENABLE_LOCAL_REPOS is set, so a hosted multi-user deployment
    cannot be used to probe the server's filesystem (the desktop sidecar sets it, like
    ENABLE_SYSTEM_ACTIONS; never set it in docker-compose);
  - git is invoked with an argument list, never through a shell, with a timeout, with
    prompts disabled and optional locks off, so it cannot hang on credentials or fight an
    editor for the index;
  - read-only: log, rev-list, for-each-ref, status. No fetch, no network.
"""
from __future__ import annotations

import asyncio
import os
import subprocess
from datetime import datetime, timedelta, timezone
from typing import Optional

from app.services.brief_signals import Signal, plural, severity_for, to_dt

GIT_TIMEOUT_S = 8
MAX_REPOS = 10
MAX_BRANCHES = 40
SILENT_DAYS = 14
_BRANCH_CANDIDATES = ("main", "master", "trunk", "develop")


def local_repos_enabled() -> bool:
    return os.getenv("ENABLE_LOCAL_REPOS", "").strip().lower() not in ("", "0", "false", "no", "off")


def _git(path: str, *args: str) -> Optional[str]:
    try:
        p = subprocess.run(
            ["git", "-C", path, *args], capture_output=True, timeout=GIT_TIMEOUT_S, stdin=subprocess.DEVNULL,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"})
    except (subprocess.TimeoutExpired, OSError):
        return None
    return p.stdout.decode("utf-8", "replace").strip() if p.returncode == 0 else None


def is_git_repo(path: str) -> bool:
    return os.path.isdir(path) and _git(path, "rev-parse", "--is-inside-work-tree") == "true"


def default_branch(path: str) -> Optional[str]:
    head = _git(path, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if head and "/" in head:
        cand = head.split("/", 1)[1]
        if _git(path, "rev-parse", "--verify", "--quiet", f"refs/heads/{cand}") is not None:
            return cand
    for cand in _BRANCH_CANDIDATES:
        if _git(path, "rev-parse", "--verify", "--quiet", f"refs/heads/{cand}") is not None:
            return cand
    return _git(path, "rev-parse", "--abbrev-ref", "HEAD")


def _count(path: str, ref: str, since: datetime, until: Optional[datetime] = None) -> int:
    args = ["rev-list", "--count", f"--since={since.isoformat()}"]
    if until:
        args.append(f"--until={until.isoformat()}")
    out = _git(path, *args, ref)
    return int(out) if out and out.isdigit() else 0


def repo_signals(path: str, now: datetime) -> list[Signal]:
    """Blocking (subprocess). Call through asyncio.to_thread."""
    path = os.path.abspath(path)
    if not is_git_repo(path):
        return []
    branch = default_branch(path)
    if not branch:
        return []
    name = os.path.basename(path.rstrip("\\/")) or path
    last_raw = _git(path, "log", "-1", "--format=%cI", branch)
    last = to_dt(last_raw)
    if not last:
        return []                                  # an empty repo has nothing to brief

    out: list[Signal] = []
    since_days = (now - last).days
    week = _count(path, branch, now - timedelta(days=7))
    prior = _count(path, branch, now - timedelta(days=14), now - timedelta(days=7))
    subjects = [ln.split("\t", 1) for ln in (_git(path, "log", f"--since={(now - timedelta(days=7)).isoformat()}",
                                                    "--format=%h%x09%s", "-n", "6", branch) or "").splitlines() if "\t" in ln]

    if since_days >= SILENT_DAYS:
        score = 78.0 if since_days >= 30 else 66.0
        out.append(Signal(
            id=f"repo_silent:{name}", kind="repo_silent", score=score, severity=severity_for(score), label=name,
            title=f"{name}: no commits to {branch} in {plural(since_days, 'day')} (last: {last.date().isoformat()})",
            evidence=[{"label": "branch", "ref": branch}, {"label": "last commit", "ref": last.date().isoformat()}],
            next_text=f"Decide: ship something in {name} or park it",
            next_why=f"No commits to {branch} in {plural(since_days, 'day')}"))
    elif week:
        out.append(Signal(
            id=f"repo_momentum:{name}", kind="repo_momentum", score=28, severity="info", label=name,
            title=f"{name}: {plural(week, 'commit')} to {branch} this week ({prior} the week before)",
            evidence=[{"label": "commit", "ref": h, "title": s} for h, s in subjects[:3]],
            detail="; ".join(s for _, s in subjects[:3])))

    refs = _git(path, "for-each-ref", "--format=%(refname:short)%09%(committerdate:iso-strict)", "refs/heads") or ""
    unmerged = []
    for line in refs.splitlines()[:MAX_BRANCHES]:
        bname, _, bdate = line.partition("\t")
        if not bname or bname == branch:
            continue
        ahead = _git(path, "rev-list", "--count", f"{branch}..{bname}")
        bdt = to_dt(bdate)
        if ahead and ahead.isdigit() and int(ahead) > 0 and bdt:
            unmerged.append((bname, int(ahead), (now - bdt).days))
    if unmerged:
        unmerged.sort(key=lambda b: -b[2])
        oldest_name, _, oldest_idle = unmerged[0]
        k = len(unmerged)
        score = min(80.0, 55 + min(k, 10) * 2 + min(oldest_idle, 60) * 0.15)
        out.append(Signal(
            id=f"repo_unmerged:{name}", kind="repo_unmerged", score=score, severity=severity_for(score), label=name,
            title=f"{name}: {plural(k, 'branch', 'branches')} not merged into {branch} "
                  f"(oldest idle {plural(oldest_idle, 'day')}: {oldest_name})",
            evidence=[{"label": "branch", "ref": b, "title": b, "detail": f"{a} ahead of {branch} · idle {plural(d, 'day')}"}
                      for b, a, d in unmerged[:3]],
            action={"type": "create_task", "priority": "medium",
                    "title": f"Merge or close {plural(k, 'unmerged branch', 'unmerged branches')} in {name}"},
            next_text=f"Merge or close {plural(k, 'branch', 'branches')} in {name}",
            next_why=f"Oldest has been idle {plural(oldest_idle, 'day')}"))

    status = _git(path, "status", "--porcelain", "-uno") or ""
    dirty = len([ln for ln in status.splitlines() if ln.strip()])
    if dirty:
        out.append(Signal(
            id=f"repo_dirty:{name}", kind="repo_dirty", score=45, severity="low", label=name,
            title=f"{name}: {plural(dirty, 'uncommitted change')} to tracked files",
            evidence=[{"label": "working tree", "ref": name}],
            next_text=f"Commit or stash the {plural(dirty, 'uncommitted change')} in {name}",
            next_why="Work that exists only on this machine"))
    return out


def configured_repos(user_prefs: Optional[dict]) -> list[str]:
    """Env-configured plus the user's own list, de-duplicated, capped. Empty unless enabled."""
    if not local_repos_enabled():
        return []
    paths: list[str] = []
    for raw in (os.getenv("BRIEF_GIT_REPOS", "") or "").replace(";", ",").split(","):
        if raw.strip():
            paths.append(raw.strip())
    mine = ((user_prefs or {}).get("brief") or {}).get("repos") or []
    paths += [p for p in mine if isinstance(p, str) and p.strip()]
    seen, out = set(), []
    for p in paths:
        key = os.path.normcase(os.path.abspath(p))
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out[:MAX_REPOS]


async def collect_repo_signals(paths: list[str], now: datetime) -> tuple[list[Signal], list[str]]:
    """Returns (signals, repos that could not be read). A bad path never fails the brief."""
    signals: list[Signal] = []
    unreadable: list[str] = []
    for p in paths:
        try:
            got = await asyncio.to_thread(repo_signals, p, now)
        except Exception:
            got = []
        if not await asyncio.to_thread(is_git_repo, p):
            unreadable.append(os.path.basename(os.path.abspath(p)) or p)
        signals += got
    return signals, unreadable
