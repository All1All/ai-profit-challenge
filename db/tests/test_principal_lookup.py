"""0019: a login role in apc_app (like apc_service) can find its principals although RLS hides the table."""
from __future__ import annotations

import psycopg

from conftest import TEST_DB, _dsn_for
from apc.db import Database


def test_lookup_functions_work_under_rls(db, ids):
    db.execute("set local role apc_app")
    assert db.execute("select count(*) from principals").fetchone()[0] == 0  # RLS: no principal set
    assert db.execute("select public.system_principal_id()").fetchone()[0] == ids.p_system
    assert db.execute("select public.agent_principal_id(%s)", (ids.agent_A,)).fetchone()[0] == ids.p_A


def test_database_helpers_use_the_lookup_functions(ids):
    database = Database(_dsn_for(TEST_DB), assume_role=True)
    assert database.system_principal() == ids.p_system
    assert database.principal_for_agent(ids.agent_B) == ids.p_B
    database.ping()


def test_lookup_functions_are_closed_to_public(db):
    db.execute("create role apc_test_outsider")
    db.execute("set local role apc_test_outsider")
    try:
        db.execute("select public.system_principal_id()")
        raise AssertionError("outsider could call system_principal_id()")
    except psycopg.errors.InsufficientPrivilege:
        pass


def test_connections_never_use_server_side_prepared_statements(ids):
    database = Database(_dsn_for(TEST_DB), assume_role=True)
    with database._connect() as conn:
        assert conn.prepare_threshold is None
