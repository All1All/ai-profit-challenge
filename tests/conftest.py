"""Runtime test fixtures: a template database (migrations + seeded challenge) cloned per test."""
from __future__ import annotations

import os
import uuid

import psycopg
import pytest

from apc.db import Database
from apc.migrate import apply_migrations
from apc.seed import seed_challenge
from apc.tools.builtin import builtin_tools

ADMIN_DSN = os.environ.get("APC_TEST_ADMIN_DSN", "postgresql://postgres:postgres@127.0.0.1:5432/postgres")
TEMPLATE = "apc_rt_template"


def dsn_for(db: str) -> str:
    return ADMIN_DSN.rpartition("/")[0] + "/" + db


@pytest.fixture(scope="session")
def seeded():
    with psycopg.connect(ADMIN_DSN, autocommit=True) as a:
        a.execute(f"drop database if exists {TEMPLATE} with (force)")
        a.execute(f"create database {TEMPLATE}")
    apply_migrations(dsn_for(TEMPLATE))
    with psycopg.connect(dsn_for(TEMPLATE)) as c:
        res = seed_challenge(c, builtin_tools())
        c.execute("update challenges set status='active', starts_at=now()-interval '1 day', ends_at=now()+interval '29 days'")
        c.commit()
    return res


@pytest.fixture()
def database(seeded):
    name = f"apc_rt_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(ADMIN_DSN, autocommit=True) as a:
        a.execute(f"create database {name} template {TEMPLATE}")
    try:
        yield Database(dsn_for(name), assume_role=True)
    finally:
        with psycopg.connect(ADMIN_DSN, autocommit=True) as a:
            a.execute(f"drop database if exists {name} with (force)")
