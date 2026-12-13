"""Database test fixtures.

Creates a throw-away database, applies every migration in order, seeds a challenge with
three competitors (A, B, C), a Competition Manager (M), an owner, a financial controller,
an auditor and a system service principal. Each test runs in a transaction that is rolled
back, so tests are independent.

Env: APC_TEST_ADMIN_DSN (default: postgresql://postgres:postgres@127.0.0.1:5432/postgres)
"""
from __future__ import annotations

import os
import pathlib
import uuid
from contextlib import contextmanager

import psycopg
import pytest

ADMIN_DSN = os.environ.get("APC_TEST_ADMIN_DSN", "postgresql://postgres:postgres@127.0.0.1:5432/postgres")
MIGRATIONS = sorted((pathlib.Path(__file__).parents[1] / "migrations").glob("*.sql"))
TEST_DB = "apc_test"


def _dsn_for(db: str) -> str:
    base, _, _ = ADMIN_DSN.rpartition("/")
    return f"{base}/{db}"


class Ids(dict):
    __getattr__ = dict.__getitem__


@pytest.fixture(scope="session")
def ids() -> Ids:
    with psycopg.connect(ADMIN_DSN, autocommit=True) as admin:
        admin.execute(f"drop database if exists {TEST_DB} with (force)")
        admin.execute(f"create database {TEST_DB}")

    i = Ids()
    with psycopg.connect(_dsn_for(TEST_DB), autocommit=True) as c:
        for f in MIGRATIONS:
            with c.transaction():
                c.execute(f.read_text())
        i.challenge = c.execute(
            "insert into challenges(name,status,starts_at,ends_at) "
            "values ('Test challenge','active',now()-interval '1 day',now()+interval '29 days') returning id"
        ).fetchone()[0]
        for code, kind, wkind in [("A", "competitor", "agent"), ("B", "competitor", "agent"),
                                  ("C", "competitor", "agent"), ("M", "manager", "control")]:
            ws = c.execute("insert into workspaces(challenge_id,kind,name) values (%s,%s,%s) returning id",
                           (i.challenge, wkind, f"ws-{code}")).fetchone()[0]
            ag = c.execute("insert into agents(challenge_id,workspace_id,code,name,kind,status) "
                           "values (%s,%s,%s,%s,%s,'active') returning id",
                           (i.challenge, ws, code, f"Agent {code}", kind)).fetchone()[0]
            pr = c.execute("insert into principals(kind,display_name,agent_id) values ('agent',%s,%s) returning id",
                           (f"agent-{code}", ag)).fetchone()[0]
            role = "agent" if kind == "competitor" else "competition_manager"
            c.execute("insert into principal_roles(principal_id,role_code,challenge_id) values (%s,%s,%s)",
                      (pr, role, i.challenge))
            i[f"ws_{code}"], i[f"agent_{code}"], i[f"p_{code}"] = ws, ag, pr
            if kind == "competitor":
                b = c.execute("insert into budgets(challenge_id,agent_id,workspace_id,approved_limit_usd) "
                              "values (%s,%s,%s,100) returning id", (i.challenge, ag, ws)).fetchone()[0]
                c.execute("insert into budget_transactions(budget_id,agent_id,tx_type,amount_usd,description) "
                          "values (%s,%s,'allocation',100,'initial allocation')", (b, ag))
                i[f"budget_{code}"] = b
        i.ws_shared = c.execute("insert into workspaces(challenge_id,kind,name) values (%s,'shared','shared') returning id",
                                (i.challenge,)).fetchone()[0]
        for name, kind, role in [("owner", "human", "owner"), ("fc", "human", "financial_controller"),
                                 ("auditor", "human", "auditor"), ("system", "service", "system")]:
            pr = c.execute("insert into principals(kind,display_name) values (%s,%s) returning id",
                           (kind, name)).fetchone()[0]
            c.execute("insert into principal_roles(principal_id,role_code,challenge_id) values (%s,%s,%s)",
                      (pr, role, None if role == "system" else i.challenge))
            i[f"p_{name}"] = pr
    return i


@pytest.fixture()
def db(ids):
    conn = psycopg.connect(_dsn_for(TEST_DB))
    try:
        yield conn
    finally:
        conn.rollback()
        conn.close()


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
