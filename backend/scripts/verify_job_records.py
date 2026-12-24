"""Verify a job-record ledger offline, against a public key you obtained separately.

    python scripts/verify_job_records.py path/to/job_records.jsonl --key <node public key, hex>

Exit code 0 when every signature and the chain hold, 1 otherwise. Without --key it trusts the key in the
first record, which shows the file is self-consistent but not who made it.
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.services import job_record  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("ledger")
    ap.add_argument("--key")
    a = ap.parse_args()
    records = [json.loads(line) for line in Path(a.ledger).read_text(encoding="utf-8").splitlines() if line.strip()]
    if not records:
        print("empty ledger")
        return 1
    key = a.key or records[0]["public_key"]
    ok, problem = job_record.verify(records, key)
    print(f"{len(records)} records, key {key[:16]}... {'(from the file itself: not proof of origin)' if not a.key else ''}")
    print("VERIFIED" if ok else f"FAILED: {problem}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
