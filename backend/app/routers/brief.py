"""Daily brief API. Owned by Workspace Domain.

    GET  /api/brief/today                         today's brief (generated once, kept for the day)
    POST /api/brief/{id}/events                   what the founder did with it (the north-star signal)
    POST /api/brief/{id}/items/{item_id}/task     turn a suggestion into a real task
    GET  /api/brief/sources, PUT /api/brief/sources   which local repo folders to read (desktop only)

Every route is scoped to the caller's workspace AND user. A brief id that belongs to someone
else is a 404, indistinguishable from one that does not exist.
"""
from __future__ import annotations

import uuid
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.services import brief_service
from app.services.identity import AuthContext, require_auth

router = APIRouter(prefix="/api/brief", tags=["brief"])


def _uuid_or_404(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise HTTPException(status_code=404, detail="Brief not found")


class EventIn(BaseModel):
    event_type: Literal["viewed", "item_opened", "task_created", "dismissed", "listened", "refreshed"]
    item_id: Optional[str] = Field(default=None, max_length=200)


class SourcesIn(BaseModel):
    repos: list[str] = Field(default_factory=list, max_length=brief_service.MAX_REPOS)


@router.get("/today")
async def today(refresh: bool = Query(False), date: Optional[str] = Query(None, max_length=10),
                auth: AuthContext = Depends(require_auth)):
    return await brief_service.get_or_create_brief(
        auth.workspace_id, auth.user_id, refresh=refresh, local_date=date)


@router.post("/{brief_id}/events")
async def record_event(brief_id: str, body: EventIn, auth: AuthContext = Depends(require_auth)):
    ok = await brief_service.record_event(auth.workspace_id, auth.user_id, _uuid_or_404(brief_id),
                                          body.event_type, body.item_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Brief not found")
    return {"ok": True}


@router.post("/{brief_id}/items/{item_id}/task")
async def task_from_item(brief_id: str, item_id: str, auth: AuthContext = Depends(require_auth)):
    task = await brief_service.create_task_from_item(
        auth.workspace_id, auth.user_id, _uuid_or_404(brief_id), item_id)
    if not task:
        raise HTTPException(status_code=404, detail="Nothing to turn into a task for that item")
    return task


@router.get("/sources")
async def get_sources(auth: AuthContext = Depends(require_auth)):
    return await brief_service.get_sources(auth.workspace_id, auth.user_id)


@router.put("/sources")
async def put_sources(body: SourcesIn, auth: AuthContext = Depends(require_auth)):
    try:
        return await brief_service.set_sources(auth.workspace_id, auth.user_id, body.repos)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
