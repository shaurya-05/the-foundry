"""A signed, hash-chained record of each H3RO job, kept on the machine that did the work.

What a record proves: this node's key signed these facts (model, time, tokens, tools, approved changes,
digests of the request and answer), and no earlier record has since been edited, dropped or reordered.
What it does not prove: nobody else countersigns it, token counts are the model server's own report,
and no energy is measured. Removing the newest records is only detectable against a saved head hash.

Files (JOB_RECORD_DIR, default ~/.found3ry/node): node_key.pem, job_records.jsonl.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import uuid
from pathlib import Path
from typing import Any, Optional

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

_LOCK = threading.Lock()


def _dir() -> Path:
    path = Path(os.getenv("JOB_RECORD_DIR") or Path.home() / ".found3ry" / "node")
    path.mkdir(parents=True, exist_ok=True)
    return path


def ledger_path() -> Path:
    return _dir() / "job_records.jsonl"


def _key() -> Ed25519PrivateKey:
    path = _dir() / "node_key.pem"
    if not path.exists():
        pem = Ed25519PrivateKey.generate().private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        try:
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
                f.write(pem)
        except FileExistsError:
            pass
    return serialization.load_pem_private_key(path.read_bytes(), password=None)


def public_key_hex() -> str:
    return _key().public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()


def _canonical(body: dict) -> bytes:
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def digest(text: str) -> str:
    return hashlib.sha256((text or "").encode()).hexdigest()


def read_records() -> list[dict]:
    path = ledger_path()
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                out.append({"corrupt": True})
    return out


def append(body: dict[str, Any]) -> dict:
    """Sign `body`, chain it to the previous record and append it. Returns the stored record."""
    with _LOCK:
        previous = read_records()
        body = {"v": 1, "id": str(uuid.uuid4()), **body,
                "prev": previous[-1].get("hash") if previous else None}
        payload = _canonical(body)
        record = {"body": body, "hash": hashlib.sha256(payload).hexdigest(),
                  "signature": _key().sign(payload).hex(), "public_key": public_key_hex()}
        with ledger_path().open("a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
        return record


def verify(records: list[dict], public_key: str) -> tuple[bool, Optional[str]]:
    """Check every record against ONE expected key (never the key a record claims) and the chain."""
    key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key))
    prev = None
    for n, record in enumerate(records, 1):
        try:
            payload = _canonical(record["body"])
            if hashlib.sha256(payload).hexdigest() != record["hash"]:
                return False, f"record {n}: contents do not match its hash"
            key.verify(bytes.fromhex(record["signature"]), payload)
            if record["body"]["prev"] != prev:
                return False, f"record {n}: chain broken (a record was removed or reordered)"
            prev = record["hash"]
        except InvalidSignature:
            return False, f"record {n}: not signed by this node"
        except (KeyError, TypeError, ValueError):
            return False, f"record {n}: unreadable"
    return True, None
