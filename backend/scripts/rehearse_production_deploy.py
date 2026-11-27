"""Rehearse a deploy against a COPY of production's database. Never touches production.

Production's database is older than the code on `main`: migrations written since were verified on
fresh databases (CI) but never on production's actual data. "It applies to an empty database" is not
"it applies to ours". This takes a consistent snapshot of the live database, streamed straight from
`pg_dump` into a throwaway Postgres of the SAME major version (nothing is written to disk, nothing is
displayed), applies the pending migrations in order, and then checks the things a deploy would break:

  1. every pending migration applies to the real data, in order, with no error;
  2. the resulting schema has every table a fresh build has (drift is reported by name);
  3. the real data survived (row counts before == after for every pre-existing table);
  4. the new daily brief runs on REAL workspace data and says what it did;
  5. the calibrated product pulse reads the copy and reports the brief as deployed.

Only counts, table names and timings are printed, never rows. The copy is destroyed at the end.

Usage:
    python scripts/rehearse_production_deploy.py [--from 019_identity_access.sql]
        [--prod-container foundry_postgres_prod] [--prod-user foundry] [--prod-db foundry_db]
Needs Docker and the pgvector/pgvector:pg18 image (match production's major version).
"""
from __future__ import annotations

import argparse
import asyncio
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, BACKEND)

C, PORT, DBN = "foundry_deploy_rehearsal", "55434", "rehearsal"
IMAGE = "pgvector/pgvector:pg18"
_fail: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {label}" + (f"   {detail}" if detail else ""))
    if not ok:
        _fail.append(label)


def psql(sql: str | None = None, stdin: bytes | None = None, container: str = C, user: str = "postgres", db: str = DBN) -> str:
    cmd = ["docker", "exec", "-i", container, "psql", "-U", user, "-d", db, "-v", "ON_ERROR_STOP=1", "-q", "-tA"]
    cmd += ["-c", sql] if sql else []
    p = subprocess.run(cmd, input=stdin, capture_output=True, timeout=600)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.decode("utf-8", "replace")[-700:])
    return p.stdout.decode("utf-8", "replace")


def counts(container: str, user: str, db: str) -> dict[str, int]:
    out = psql("SELECT table_name || '|' || (xpath('/row/c/text()', query_to_xml(format('select count(*) as c from %I', table_name), "
               "false, true, '')))[1]::text FROM information_schema.tables WHERE table_schema='public' AND table_type='BASE TABLE'",
               container=container, user=user, db=db)
    return {k: int(v) for k, v in (ln.split("|") for ln in out.splitlines() if "|" in ln)}


def tables(container: str, user: str, db: str) -> set[str]:
    return set(psql("SELECT table_name FROM information_schema.tables WHERE table_schema='public' AND table_type='BASE TABLE'",
                    container=container, user=user, db=db).split())


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from", dest="start", default="019_identity_access.sql", help="first pending migration file")
    ap.add_argument("--prod-container", default="foundry_postgres_prod")
    ap.add_argument("--prod-user", default="foundry")
    ap.add_argument("--prod-db", default="foundry_db")
    a = ap.parse_args()

    mig_dir = os.path.join(BACKEND, "migrations")
    order = [ln.strip() for ln in open(os.path.join(mig_dir, "order.txt"), encoding="utf-8")
             if ln.strip() and not ln.lstrip().startswith("#")]
    if a.start not in order:
        raise SystemExit(f"{a.start} is not in migrations/order.txt")
    pending = order[order.index(a.start):]

    before_prod = counts(a.prod_container, a.prod_user, a.prod_db)          # read-only
    tables_before = set(before_prod)
    print(f"production snapshot: {len(tables_before)} tables, {sum(before_prod.values())} rows in total (counts only)")

    subprocess.run(["docker", "rm", "-f", C], capture_output=True)
    subprocess.run(["docker", "run", "-d", "--rm", "--name", C, "-e", "POSTGRES_PASSWORD=x", "-e", f"POSTGRES_DB={DBN}",
                    "-p", f"{PORT}:5432", IMAGE], check=True, capture_output=True)
    code = 1
    try:
        for _ in range(90):
            if subprocess.run(["docker", "exec", C, "pg_isready", "-U", "postgres", "-d", DBN], capture_output=True).returncode == 0:
                break
            time.sleep(1)
        time.sleep(2)

        # Stream the snapshot: pg_dump (read-only, consistent) -> psql in the throwaway. No file is written.
        t0 = time.time()
        dump = subprocess.Popen(["docker", "exec", a.prod_container, "pg_dump", "-U", a.prod_user, "-d", a.prod_db,
                                 "--no-owner", "--no-privileges"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        load = subprocess.run(["docker", "exec", "-i", C, "psql", "-U", "postgres", "-d", DBN, "-q", "-v", "ON_ERROR_STOP=1"],
                              stdin=dump.stdout, capture_output=True, timeout=900)
        dump.stdout.close()
        dump.wait()
        check("snapshot of production restored into the throwaway copy",
              dump.returncode == 0 and load.returncode == 0, f"{time.time() - t0:.1f}s"
              + ("" if load.returncode == 0 else " :: " + load.stderr.decode("utf-8", "replace")[-300:]))
        if load.returncode != 0 or dump.returncode != 0:
            return 1
        copy_before = counts(C, "postgres", DBN)
        check("the copy has exactly production's rows (counts match table by table)", copy_before == before_prod)

        applied = []
        for f in pending:
            t = time.time()
            try:
                psql(stdin=open(os.path.join(mig_dir, f), "rb").read())
                applied.append(f)
                print(f"        applied {f} ({time.time() - t:.2f}s)")
            except RuntimeError as e:
                check(f"migration {f} applies to production's real data", False, str(e)[:300])
                break
        check(f"all {len(pending)} pending migrations apply, in order, to production's real data", len(applied) == len(pending))

        after = counts(C, "postgres", DBN)
        lost = {t: (before_prod[t], after.get(t)) for t in before_prod if after.get(t) != before_prod[t]}
        check("no pre-existing table lost or gained a row", not lost, str(lost) if lost else "")

        # What a fresh build creates, from the same migration chain.
        fresh = "foundry_fresh_ref"
        psql(f"CREATE DATABASE {fresh}")
        for f in order:
            psql(stdin=open(os.path.join(mig_dir, f), "rb").read(), db=fresh)
        gap_missing = tables(C, "postgres", fresh) - tables(C, "postgres", DBN)
        gap_extra = tables(C, "postgres", DBN) - tables(C, "postgres", fresh)
        check("after the migrations production's copy has every table a fresh build has", not gap_missing,
              f"missing: {sorted(gap_missing)}" if gap_missing else "")
        if gap_extra:
            print(f"        (tables only in production, kept: {sorted(gap_extra)})")

        # The daily brief on REAL workspace data, then the calibrated pulse on the copy.
        os.environ.update({"DATABASE_BACKEND": "postgres", "DATABASE_URL": f"postgresql://postgres:x@localhost:{PORT}/{DBN}",
                           "ENABLE_LOCAL_REPOS": "", "BRIEF_USE_LLM": "0"})
        code = asyncio.run(brief_on_real_data())
        import product_pulse as pp
        P, errors = pp.collect(pp.Db(C, "postgres", DBN))
        check("the product pulse reads the migrated copy with no query errors", errors == [], str(errors))
        check("and reports the daily brief as deployed", P["brief"].get("deployed") is True)
    finally:
        subprocess.run(["docker", "rm", "-f", C], capture_output=True)
    print()
    print("DEPLOY REHEARSAL FAILED: " + ", ".join(_fail) if (_fail or code) else
          "DEPLOY REHEARSAL PASSED: the pending migrations apply to production's real data and the new build runs on it.")
    return 1 if (_fail or code) else 0


async def brief_on_real_data() -> int:
    from app.db.postgres import close_pool, get_pool
    from app.services import brief_service as svc
    from datetime import datetime, timezone

    pool = await get_pool()
    async with pool.acquire() as c:
        # The account with the most prompts: the realest workspace in the copy. Only ids leave this query.
        row = await c.fetchrow(
            "SELECT m.user_id::text AS u, m.workspace_id::text AS w, count(*) AS n FROM copilot_messages m "
            "WHERE m.role='user' GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 1")
    if not row:
        check("a real workspace exists to brief", False)
        await close_pool()
        return 1
    t = time.time()
    b = await svc.get_or_create_brief(row["w"], row["u"], use_llm=False, now=datetime.now(timezone.utc))
    ms = int((time.time() - t) * 1000)
    needs = next(s for s in b["sections"] if s["key"] == "needs")["items"]
    check("the daily brief generates on the real workspace with the new code", bool(b["headline"]),
          f"{ms} ms, {b['coverage']['counts']['signals']} signals, {len(needs)} items need attention, {len(b['next_actions'])} actions")
    check("it says what it read and what it did not", bool(b["coverage"]["sources"]) and bool(b["coverage"]["not_connected"]))
    again = await svc.get_or_create_brief(row["w"], row["u"], use_llm=False, now=datetime.now(timezone.utc))
    check("a second open returns the stored brief", again["id"] == b["id"])
    await close_pool()
    return 0


if __name__ == "__main__":
    sys.exit(main())
