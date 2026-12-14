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

    def _connect(self) -> psycopg.Connection:
        # prepare_threshold=None: no server-side prepared statements, which the Supabase pooler in
        # transaction mode (port 6543) cannot keep across pooled backends (DuplicatePreparedStatement).
        return psycopg.connect(self.dsn, row_factory=dict_row, prepare_threshold=None)

    @contextmanager
    def session(self, principal_id: UUID | str) -> Iterator[psycopg.Connection]:
        with self._connect() as conn:
            with conn.transaction():
                if self.assume_role:
                    conn.execute("set local role apc_app")
                conn.execute("select set_config('app.principal_id', %s, true)", (str(principal_id),))
                yield conn

    @contextmanager
    def admin(self) -> Iterator[psycopg.Connection]:
        """Owner connection (bypasses RLS). Only for migrations and seeding."""
        with self._connect() as conn:
            with conn.transaction():
                yield conn

    @contextmanager
    def _service(self) -> Iterator[psycopg.Connection]:
        """Connection as apc_app with no principal yet: only for the 0019 lookup functions."""
        with self._connect() as conn:
            with conn.transaction():
                if self.assume_role:
                    conn.execute("set local role apc_app")
                yield conn

    def ping(self) -> None:
        with self._service() as c:
            c.execute("select 1")

    def principal_for_agent(self, agent_id: UUID | str) -> UUID:
        with self._service() as c:
            row = c.execute("select public.agent_principal_id(%s) as id", (str(agent_id),)).fetchone()
        if not row or row["id"] is None:
            raise LookupError(f"no active principal for agent {agent_id}")
        return row["id"]

    def system_principal(self) -> UUID:
        with self._service() as c:
            row = c.execute("select public.system_principal_id() as id").fetchone()
        if not row or row["id"] is None:
            raise LookupError("no system principal configured")
        return row["id"]
