"""Apply SQL migrations in order (Python twin of db/migrate.sh, used by tests and tooling)."""
from __future__ import annotations

import sys
from pathlib import Path

import psycopg

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "db" / "migrations"


def apply_migrations(dsn: str, directory: Path = MIGRATIONS_DIR) -> list[str]:
    applied: list[str] = []
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("create table if not exists public.schema_migrations "
                     "(version text primary key, applied_at timestamptz not null default now())")
        done = {r[0] for r in conn.execute("select version from public.schema_migrations")}
        for f in sorted(directory.glob("*.sql")):
            if f.stem in done:
                continue
            with conn.transaction():
                conn.execute(f.read_text())
                conn.execute("insert into public.schema_migrations(version) values (%s)", (f.stem,))
            applied.append(f.stem)
    return applied


if __name__ == "__main__":
    for v in apply_migrations(sys.argv[1]):
        print("applied", v)
