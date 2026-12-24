"""Signed job records for the signed-in workspace (see app/services/job_record.py)."""
from fastapi import APIRouter, Depends, Query

from app.services import job_record
from app.services.identity import AuthContext, require_auth

router = APIRouter(prefix="/api/jobs", tags=["jobs"])


@router.get("")
async def list_jobs(limit: int = Query(20, ge=1, le=200), auth: AuthContext = Depends(require_auth)):
    mine = [r for r in job_record.read_records() if r.get("body", {}).get("workspace") == auth.workspace_id]
    return {"node_public_key": job_record.public_key_hex(), "records": mine[-limit:][::-1]}


@router.get("/verify")
async def verify_ledger(auth: AuthContext = Depends(require_auth)):
    """Checks the whole node ledger; returns only a verdict and a count, never other workspaces' records."""
    records = job_record.read_records()
    ok, problem = job_record.verify(records, job_record.public_key_hex())
    return {"ok": ok, "problem": problem, "records": len(records), "head": records[-1].get("hash") if records else None,
            "node_public_key": job_record.public_key_hex()}
