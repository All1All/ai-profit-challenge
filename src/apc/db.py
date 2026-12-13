"""Database access with a per-transaction principal (drives Row Level Security).

Every unit of work runs inside `Database.session(principal_id)`: one transaction, the
application role (`apc_app`, no BYPASSRLS) and `app.principal_id` set locally. Agents never
receive connection strings; only platform services use this module.
"""
from __future__ import annotations

import os
from contextlib import contextmanager
from typing import Iterator
from uuid import UUID

import psycopg
from psycopg.rows import dict_row


class Database:
    def __init__(self, dsn: str | None = None, *, assume_role: bool = True):
        """`assume_role=True` issues `SET LOCAL ROLE apc_app`; use it when the DSN user is the
        schema owner (local/test). In staging/prod connect as a login role that is a member of
        apc_app and set assume_role=False."""
        self.dsn = dsn or os.environ["DATABASE_URL"]
        self.assume_role = assume_role

    @contextmanager
    def session(self, principal_id: UUID | str) -> Iterator[psycopg.Connection]:
        with psycopg.connect(self.dsn, row_factory=dict_row) as conn:
            with conn.transaction():
                if self.assume_role:
                    conn.execute("set local role apc_app")
                conn.execute("select set_config('app.principal_id', %s, true)", (str(principal_id),))
                yield conn

    @contextmanager
    def admin(self) -> Iterator[psycopg.Connection]:
        """Owner connection (bypasses RLS). Only for migrations and seeding."""
        with psycopg.connect(self.dsn, row_factory=dict_row) as conn:
            with conn.transaction():
                yield conn

    def principal_for_agent(self, agent_id: UUID | str) -> UUID:
        with self.admin() as c:
            row = c.execute("select id from principals where agent_id = %s and is_active", (str(agent_id),)).fetchone()
        if not row:
            raise LookupError(f"no active principal for agent {agent_id}")
        return row["id"]

    def system_principal(self) -> UUID:
        with self.admin() as c:
            row = c.execute(
                "select p.id from principals p join principal_roles r on r.principal_id = p.id "
                "where p.kind = 'service' and r.role_code = 'system' and r.revoked_at is null and p.is_active "
                "order by p.created_at limit 1"
            ).fetchone()
        if not row:
            raise LookupError("no system principal configured")
        return row["id"]
