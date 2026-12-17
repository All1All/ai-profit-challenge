"""Prove a backup can be restored: compare the restored copy with the source database.

Env:
  BACKUP_SOURCE_DSN   the database that was dumped (never printed)
  BACKUP_RESTORED_DSN the scratch database the dump was restored into

Checks, for the public schema: the same tables, the same row count in every table, the same
applied migrations, RLS still enabled on every table, and the same number of policies and
functions. Prints only names and counts, never row contents or credentials.
Exit code 0 only when everything matches.
"""
from __future__ import annotations

import os
import sys

import psycopg

TABLES = """select c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace
            where n.nspname = 'public' and c.relkind = 'r' order by 1"""
SHAPE = {
    "policies": "select count(*) from pg_policies where schemaname = 'public'",
    "functions": """select count(*) from pg_proc p join pg_namespace n on n.oid = p.pronamespace
                    where n.nspname = 'public'""",
    "tables_without_rls": """select count(*) from pg_class c join pg_namespace n on n.oid = c.relnamespace
                             where n.nspname = 'public' and c.relkind = 'r' and not c.relrowsecurity""",
    "triggers": """select count(*) from pg_trigger t join pg_class c on c.oid = t.tgrelid
                   join pg_namespace n on n.oid = c.relnamespace where n.nspname = 'public' and not t.tgisinternal""",
}


def snapshot(dsn: str) -> dict:
    with psycopg.connect(dsn, connect_timeout=15) as c:
        c.execute("set transaction isolation level repeatable read, read only")
        tables = [r[0] for r in c.execute(TABLES)]
        counts = {t: c.execute(f'select count(*) from public."{t}"').fetchone()[0] for t in tables}
        shape = {k: c.execute(q).fetchone()[0] for k, q in SHAPE.items()}
        migrations = [r[0] for r in c.execute("select version from public.schema_migrations order by 1")] \
            if "schema_migrations" in tables else []
    return {"counts": counts, "shape": shape, "migrations": migrations}


def main() -> int:
    src_dsn, dst_dsn = os.environ.get("BACKUP_SOURCE_DSN", ""), os.environ.get("BACKUP_RESTORED_DSN", "")
    if not src_dsn or not dst_dsn:
        print("BACKUP_SOURCE_DSN and BACKUP_RESTORED_DSN are required")
        return 1
    try:
        src, dst = snapshot(src_dsn), snapshot(dst_dsn)
    except psycopg.OperationalError as exc:
        print("Connection failed:", str(exc).splitlines()[0] if str(exc) else type(exc).__name__)
        return 1

    problems = []
    if set(src["counts"]) != set(dst["counts"]):
        problems.append(f"tables differ: missing {sorted(set(src['counts']) - set(dst['counts']))}, "
                        f"extra {sorted(set(dst['counts']) - set(src['counts']))}")
    for t in sorted(src["counts"]):
        a, b = src["counts"][t], dst["counts"].get(t)
        mark = "ok" if a == b else "MISMATCH"
        print(f"{t:40s} source={a:<8} restored={b!s:<8} {mark}")
        if a != b:
            problems.append(f"{t}: {a} != {b}")
    for k in SHAPE:
        print(f"{k:40s} source={src['shape'][k]:<8} restored={dst['shape'][k]:<8}")
        if src["shape"][k] != dst["shape"][k]:
            problems.append(f"{k}: {src['shape'][k]} != {dst['shape'][k]}")
    if src["shape"]["tables_without_rls"] != 0:
        problems.append("source has tables without RLS")
    if src["migrations"] != dst["migrations"]:
        problems.append("applied migrations differ")
    print(f"migrations: {len(src['migrations'])} source, {len(dst['migrations'])} restored")
    print(f"rows: {sum(src['counts'].values())} source, {sum(v or 0 for v in dst['counts'].values())} restored")

    if problems:
        print("RESTORE CHECK FAILED:")
        for p in problems:
            print(" -", p)
        return 1
    print("RESTORE CHECK PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
