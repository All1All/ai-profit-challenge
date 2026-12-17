"""Cross-agent isolation sweep (Phase 7).

Instead of hand-picking tables, this walks the live catalog: every public table that is scoped
to an agent (agent_id / owner_agent_id / workspace_id column) gets one synthesized row that
belongs to competitor B. Then, acting as competitor A through the application role, the test
checks that A can neither read, change, delete, nor create B's rows in any of them.

A new table added by a later migration is picked up automatically; if the synthesizer cannot
build a row for it, the test fails and names the table, so it cannot slip through unchecked.
"""
from __future__ import annotations

import re
import uuid

import psycopg
import pytest

from db_helpers import acting

SCOPE_COLUMNS = ("agent_id", "owner_agent_id", "workspace_id")

# Tables whose agent-scoped rows are visible to every competitor by design (see decision log):
#   agents    - competitor names and codes are public inside the challenge (D-005)
#   tools     - shared catalog rows; private tools are checked by owner_agent_id below
VISIBLE_BY_DESIGN = {"agents"}

# Rows that already exist for B in the fixture, so nothing needs synthesizing for them.
PRE_SEEDED = {"agents", "workspaces", "principals", "budgets", "budget_transactions"}

# Values the generic synthesizer cannot guess from the catalog.
OVERRIDES: dict[str, dict[str, object]] = {
    "tools": {"is_shared": False, "requires_approval": True, "code": lambda: f"sweep-tool-{uuid.uuid4().hex[:8]}"},
    "agent_permissions": {"max_risk_level": 1, "permission_code": "sweep:read"},
    "evaluations": {"period_start": "2026-01-01", "period_end": "2026-01-02"},
    "tool_requests": {"requested_tool_name": "sweep tool"},
    "agent_products": {"provider_product_id": lambda: f"sweep-prod-{uuid.uuid4().hex[:8]}"},
}


def _tables(conn) -> list[str]:
    rows = conn.execute("""
        select c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace
        where n.nspname = 'public' and c.relkind = 'r'
          and exists (select 1 from information_schema.columns k
                      where k.table_schema = 'public' and k.table_name = c.relname
                        and k.column_name = any(%s))
        order by 1""", (list(SCOPE_COLUMNS),)).fetchall()
    return [r[0] for r in rows]


def _columns(conn, table: str) -> list[dict]:
    return [dict(zip(("name", "type", "udt", "nullable", "default"), r)) for r in conn.execute("""
        select column_name, data_type, udt_name, is_nullable = 'YES',
               coalesce(column_default, nullif(is_identity, 'NO'), nullif(is_generated, 'NEVER'))
        from information_schema.columns where table_schema = 'public' and table_name = %s
        order by ordinal_position""", (table,))]


def _fks(conn, table: str) -> dict[str, str]:
    """column -> referenced table (single-column FKs)."""
    out = {}
    for col, ref in conn.execute("""
        select a.attname, c.confrelid::regclass::text from pg_constraint c
        join pg_attribute a on a.attrelid = c.conrelid and a.attnum = c.conkey[1]
        where c.contype = 'f' and c.conrelid = %s::regclass and array_length(c.conkey, 1) = 1""",
                                 (f"public.{table}",)):
        out[col] = ref.removeprefix("public.")
    return out


def _allowed_values(conn, table: str) -> dict[str, list[str]]:
    """Text columns restricted by CHECK (col = ANY (ARRAY['a','b'])) -> their first allowed values."""
    out: dict[str, list[str]] = {}
    for (defn,) in conn.execute("select pg_get_constraintdef(oid) from pg_constraint "
                                "where contype = 'c' and conrelid = %s::regclass", (f"public.{table}",)):
        m = re.match(r"CHECK \(\(\(?(\w+) = ANY \(ARRAY\[(.*)\]\)\)", defn)
        if m:
            out.setdefault(m.group(1), re.findall(r"'([^']*)'::text", m.group(2)))
    return out


class Synth:
    def __init__(self, conn, ids):
        self.conn, self.ids, self.made = conn, ids, {}
        self.owner = {"agent_id": ids.agent_B, "owner_agent_id": ids.agent_B, "workspace_id": ids.ws_B,
                      "challenge_id": ids.challenge, "budget_id": ids.budget_B}

    def row_for(self, table: str):
        """Insert one row owned by B into table (and any parents it needs); return its id."""
        if table in self.made:
            return self.made[table]
        if table == "agents":
            return self.ids.agent_B
        if table == "workspaces":
            return self.ids.ws_B
        if table == "budgets":
            return self.ids.budget_B
        if table == "challenges":
            return self.ids.challenge
        if table == "principals":
            return self.ids.p_B
        existing = self.conn.execute(f"select {_pk(self.conn, table)} from {table} limit 1").fetchone() if table not in _agent_tables(self.conn) else None
        if existing:                                   # global catalog tables (skills, roles, ...): reuse a row
            self.made[table] = existing[0]
            return existing[0]
        values = self.values_for(table)
        cols = list(values)
        has_id = any(c["name"] == "id" for c in _columns(self.conn, table))
        sql = (f"insert into {table} ({', '.join(cols)}) values ({', '.join(['%s'] * len(cols))}) "
               f"returning {'id' if has_id else 'true'}")
        new_id = self.conn.execute(sql, [values[c] for c in cols]).fetchone()[0]
        self.made[table] = new_id
        return new_id

    def values_for(self, table: str, owner: dict | None = None) -> dict:
        owner = owner or self.owner
        fks, allowed, extra = _fks(self.conn, table), _allowed_values(self.conn, table), OVERRIDES.get(table, {})
        values: dict[str, object] = {}
        for col in _columns(self.conn, table):
            name = col["name"]
            if name in extra:
                values[name] = extra[name]() if callable(extra[name]) else extra[name]
            elif name in owner and name in fks | {k: None for k in SCOPE_COLUMNS}:
                values[name] = owner[name]
            elif name in fks and not col["nullable"]:
                values[name] = self.row_for(fks[name])
            elif col["nullable"] or col["default"] is not None:
                continue
            elif name in allowed:
                values[name] = allowed[name][0]
            else:
                values[name] = _sample(col)
        return values


def _pk(conn, table: str) -> str:
    return conn.execute("""select a.attname from pg_index i join pg_attribute a
        on a.attrelid = i.indrelid and a.attnum = i.indkey[0]
        where i.indrelid = %s::regclass and i.indisprimary""", (f"public.{table}",)).fetchone()[0]


def _agent_tables(conn) -> set[str]:
    return set(_tables(conn))


def _sample(col: dict):
    t, udt = col["type"], col["udt"]
    if t == "character":
        return "USD"                                   # char(3) currency codes
    if t in ("text", "character varying"):
        return "sweep value long enough for length checks"
    if t in ("integer", "smallint", "bigint", "numeric", "double precision", "real"):
        return 1
    if t == "boolean":
        return False
    if t == "uuid":
        return str(uuid.uuid4())
    if t.startswith("timestamp") or t == "date":
        return "now"
    if t == "interval":
        return "1 day"
    if t in ("jsonb", "json"):
        return psycopg.types.json.Jsonb([])
    if t == "ARRAY":
        return []
    raise AssertionError(f"no sample for {col['name']} ({t}/{udt})")


@pytest.fixture()
def swept(db, ids):
    """B owns one row in every agent-scoped table. Triggers are off while seeding (superuser only)."""
    db.execute("set local session_replication_role = replica")
    synth, failures = Synth(db, ids), {}
    for table in _tables(db):
        if table in PRE_SEEDED:
            continue
        sp = f"sp_{uuid.uuid4().hex[:8]}"
        db.execute(f"savepoint {sp}")
        try:
            synth.row_for(table)
        except (psycopg.Error, AssertionError) as e:
            db.execute(f"rollback to savepoint {sp}")
            failures[table] = str(e).splitlines()[0]
    db.execute("set local session_replication_role = origin")
    assert not failures, f"could not synthesize rows for: {failures}"
    return synth


def _b_rows(db, table: str, ids) -> str:
    cols = {c["name"] for c in _columns(db, table)}
    conds = []
    if "agent_id" in cols:
        conds.append(f"agent_id = '{ids.agent_B}'")
    if "owner_agent_id" in cols:
        conds.append(f"owner_agent_id = '{ids.agent_B}'")
    if "workspace_id" in cols:
        conds.append(f"workspace_id = '{ids.ws_B}'")
    return " or ".join(conds)


def test_every_agent_table_has_a_row_for_b(db, ids, swept):
    empty = [t for t in _tables(db)
             if db.execute(f"select count(*) from {t} where {_b_rows(db, t, ids)}").fetchone()[0] == 0]
    assert empty == []
    assert len(_tables(db)) >= 20          # the sweep really covers the schema


def test_competitor_cannot_read_other_competitor_rows(db, ids, swept):
    leaks = {}
    with acting(db, ids.p_A):
        for t in _tables(db):
            if t in VISIBLE_BY_DESIGN:
                continue
            n = db.execute(f"select count(*) from {t} where {_b_rows(db, t, ids)}").fetchone()[0]
            if n:
                leaks[t] = n
    assert leaks == {}


def _scope_col(db, table: str) -> str:
    names = {c["name"] for c in _columns(db, table)}
    return next(c for c in SCOPE_COLUMNS if c in names)


def _try(db, sql: str) -> int | str:
    sp = f"sp_{uuid.uuid4().hex[:8]}"
    db.execute(f"savepoint {sp}")
    try:
        cur = db.execute(sql)
        db.execute(f"release savepoint {sp}")
        return cur.rowcount
    except psycopg.Error as e:
        db.execute(f"rollback to savepoint {sp}")
        return type(e).__name__


def test_competitor_cannot_change_or_delete_other_competitor_rows(db, ids, swept):
    changed = {}
    with acting(db, ids.p_A):
        for t in _tables(db):
            where = _b_rows(db, t, ids)
            for sql in (f"update {t} set {_scope_col(db, t)} = {_scope_col(db, t)} where {where}", f"delete from {t} where {where}"):
                r = _try(db, sql)
                if isinstance(r, int) and r > 0:
                    changed[sql] = r
    assert changed == {}
    # and B's rows are all still there, unchanged in count
    for t in _tables(db):
        assert db.execute(f"select count(*) from {t} where {_b_rows(db, t, ids)}").fetchone()[0] > 0, t


def test_competitor_cannot_create_rows_for_other_competitor(db, ids, swept):
    created = {}
    for t in _tables(db):
        if t in PRE_SEEDED:
            continue
        values = swept.values_for(t)
        cols = list(values)
        sql = f"insert into {t} ({', '.join(cols)}) values ({', '.join(['%s'] * len(cols))})"
        with acting(db, ids.p_A):
            sp = f"sp_{uuid.uuid4().hex[:8]}"
            db.execute(f"savepoint {sp}")
            try:
                db.execute(sql, [values[c] for c in cols])
                created[t] = "inserted"
            except psycopg.Error:
                pass
            finally:
                db.execute(f"rollback to savepoint {sp}")
    assert created == {}


def test_control_competitor_can_read_its_own_rows(db, ids, swept):
    """Negative control: the same synthesized rows, owned by A, ARE visible to A in most tables,
    so the zero counts above come from RLS and not from a broken query."""
    db.execute("set local session_replication_role = replica")
    own = Synth(db, ids)
    own.owner = {"agent_id": ids.agent_A, "owner_agent_id": ids.agent_A, "workspace_id": ids.ws_A,
                 "challenge_id": ids.challenge, "budget_id": ids.budget_A}
    for t in _tables(db):
        if t not in PRE_SEEDED:
            own.row_for(t)
    db.execute("set local session_replication_role = origin")
    a_rows = lambda t: _b_rows(db, t, ids).replace(str(ids.agent_B), str(ids.agent_A)).replace(str(ids.ws_B), str(ids.ws_A))  # noqa: E731
    with acting(db, ids.p_A):
        visible = [t for t in _tables(db) if db.execute(f"select count(*) from {t} where {a_rows(t)}").fetchone()[0] > 0]
    hidden = sorted(set(_tables(db)) - set(visible))
    assert set(hidden) <= {"audit_logs", "principal_roles"}   # hidden from agents by design


def test_indirectly_scoped_tables(db, ids, swept):
    """Tables tied to an agent only through a parent row (approval_decisions) follow the parent."""
    req_b = swept.made["approval_requests"]
    db.execute("insert into approval_decisions(approval_request_id,decision,decided_by,channel) "
               "values (%s,'rejected',%s,'dashboard')", (req_b, ids.p_owner))
    with acting(db, ids.p_A):
        assert db.execute("select count(*) from approval_decisions where approval_request_id=%s", (req_b,)).fetchone()[0] == 0
    with acting(db, ids.p_B):
        assert db.execute("select count(*) from approval_decisions where approval_request_id=%s", (req_b,)).fetchone()[0] == 1
    unscoped = {r[0] for r in db.execute("""
        select c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace
        where n.nspname = 'public' and c.relkind = 'r' and c.relname <> 'schema_migrations'
          and not exists (select 1 from information_schema.columns k where k.table_schema = 'public'
                          and k.table_name = c.relname and k.column_name = any(%s))""", (list(SCOPE_COLUMNS),))}
    # every table outside the sweep is either challenge-wide by design or covered just above
    assert unscoped <= {"approval_decisions", "challenges", "infrastructure_costs", "ops_health_runs", "owner_protected_entities", "roles",
                        "shared_knowledge",
                        "skills", "webhook_events", "workspaces", "x_accounts", "x_oauth_requests"}, unscoped
    # Payment webhook log: platform and owner only, never agents.
    db.execute("insert into webhook_events(provider,event_id,event_type,outcome) values ('polar','evt_sweep','order.paid','verified')")
    with acting(db, ids.p_A):
        assert db.execute("select count(*) from webhook_events").fetchone()[0] == 0
    with acting(db, ids.p_owner):
        assert db.execute("select count(*) from webhook_events").fetchone()[0] == 1
    # Store X account tokens (D-050): the platform only, never agents or the owner's own session.
    db.execute("insert into x_accounts(challenge_id,access_token_enc,expires_at) values (%s,'enc',now())", (ids.challenge,))
    for p in (ids.p_A, ids.p_owner):
        with acting(db, p):
            assert db.execute("select count(*) from x_accounts").fetchone()[0] == 0
