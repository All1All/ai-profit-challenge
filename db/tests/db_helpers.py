"""Helpers for database tests (separate module name to avoid clashing with tests/conftest.py)."""
from __future__ import annotations

import uuid
from contextlib import contextmanager

import psycopg


@contextmanager
def acting(conn, principal_id):
    """Run statements as the application role with the given principal (RLS enforced)."""
    conn.execute("set local role apc_app")
    conn.execute("select set_config('app.principal_id', %s, true)", (str(principal_id),))
    try:
        yield conn
    finally:
        conn.execute("reset role")
        conn.execute("select set_config('app.principal_id', '', true)")


@contextmanager
def expect_error(conn, *fragments: str):
    """Assert the block raises a DB error whose message contains one of the fragments."""
    sp = f"sp_{uuid.uuid4().hex[:8]}"
    conn.execute(f"savepoint {sp}")
    try:
        yield
    except psycopg.Error as e:  # noqa: PERF203
        conn.execute(f"rollback to savepoint {sp}")
        msg = str(e)
        assert any(f in msg for f in fragments), f"unexpected error: {msg}"
        return
    raise AssertionError(f"expected an error containing one of {fragments}")
