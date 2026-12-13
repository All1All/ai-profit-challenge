"""Verify the staging database and prepare it for the platform.

Reads the connection string from SUPABASE_STAGING_DB_URL (never printed) and:
  1. checks the connection and the server version;
  2. applies any migration in db/migrations that staging has not recorded yet;
  3. confirms every local migration is recorded on staging;
  4. seeds the challenge (3 competitors, manager, owner, system principal) once,
     only when no challenge exists yet. Owner Telegram id: TELEGRAM_OWNER_USER_ID;
  5. links the owner to the dashboard sign-in when the project has exactly one Supabase
     Auth user (sign-ups are closed, so that user is the one the owner created). With
     more than one user it links nothing and says so.

Prints only counts and ids, never credentials. Safe to re-run.
"""
from __future__ import annotations

import os
import sys

import psycopg

from apc.engines import all_tools
from apc.engines.skills import CapabilityEvaluator
from apc.migrate import MIGRATIONS_DIR, apply_migrations
from apc.seed import seed_challenge


def main() -> int:
    dsn = os.environ.get("SUPABASE_STAGING_DB_URL", "").strip()
    if not dsn:
        print("Repository secret SUPABASE_STAGING_DB_URL is not set")
        return 1
    owner_tg = os.environ.get("TELEGRAM_OWNER_USER_ID", "").strip()

    try:
        with psycopg.connect(dsn, connect_timeout=15) as conn:
            version = conn.execute("show server_version").fetchone()[0]
    except psycopg.OperationalError as exc:
        # The driver message can echo host and user but never the password; keep only its first line.
        print("Connection failed:", str(exc).splitlines()[0] if str(exc) else type(exc).__name__)
        return 1
    print(f"Connected. PostgreSQL {version}")

    applied = apply_migrations(dsn)
    print(f"Migrations applied in this run: {len(applied)} {applied}")

    local = sorted(f.stem for f in MIGRATIONS_DIR.glob("*.sql"))
    with psycopg.connect(dsn) as conn:
        recorded = {r[0] for r in conn.execute("select version from public.schema_migrations")}
        missing = [m for m in local if m not in recorded]
        if missing:
            print("Staging is missing migrations:", missing)
            return 1
        print(f"All {len(local)} migrations recorded on staging.")

        existing = conn.execute("select id, name, status from public.challenges order by created_at").fetchall()
        if existing:
            print(f"Challenge already seeded: {existing[0][0]} ({existing[0][1]}, status {existing[0][2]}). Seed skipped.")
        else:
            res = seed_challenge(conn, all_tools(CapabilityEvaluator(None)),
                                 owner_telegram_user_id=int(owner_tg) if owner_tg else None)
            conn.commit()
            print(f"Seeded challenge {res.challenge_id} with agents {sorted(res.agents)}; "
                  f"owner Telegram linked: {bool(owner_tg)}")

        owner = conn.execute(
            "select p.id, p.auth_user_id from principals p join principal_roles r on r.principal_id = p.id "
            "where r.role_code = 'owner' and r.revoked_at is null order by p.created_at limit 1").fetchone()
        has_auth = conn.execute("select to_regclass('auth.users') is not null").fetchone()[0]
        if owner and owner[1]:
            print("Owner dashboard sign-in: already linked.")
        elif owner and has_auth:
            users = conn.execute("select id from auth.users where deleted_at is null").fetchall()
            if len(users) == 1:
                system = conn.execute(
                    "select p.id from principals p join principal_roles r on r.principal_id = p.id "
                    "where p.kind = 'service' and r.role_code = 'system' and r.revoked_at is null limit 1").fetchone()[0]
                with conn.transaction():
                    conn.execute("select set_config('app.principal_id', %s, true)", (str(system),))
                    conn.execute("select link_auth_user(%s, %s)", (owner[0], users[0][0]))
                print("Owner dashboard sign-in: linked to the project's only Auth user.")
            else:
                print(f"Owner dashboard sign-in: not linked ({len(users)} Auth users; expected exactly 1).")
        else:
            print("Owner dashboard sign-in: no Supabase Auth on this database; skipped.")

        counts = conn.execute(
            "select (select count(*) from agents), (select count(*) from budgets),"
            " (select coalesce(sum(amount_usd),0) from budget_transactions),"
            " (select count(*) from principals where telegram_user_id is not null),"
            " (select count(*) from tools), (select count(*) from skills)").fetchone()
        print("agents={} budgets={} allocated_usd={} owner_telegram_links={} tools={} skills={}".format(*counts))
    return 0


if __name__ == "__main__":
    sys.exit(main())
