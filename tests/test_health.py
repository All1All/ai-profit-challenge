"""Phase 7 monitoring: health findings, alert de-duplication, the monitor script end to end."""
from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg
import pytest

from apc.ops.health import Finding, check, decide_alert, format_alert, last_notified, record

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)


@pytest.fixture()
def conn(database):
    with psycopg.connect(database.dsn, autocommit=True) as c:
        yield c


def keys(findings):
    return {f.key for f in findings}


def test_healthy_platform_has_no_findings_except_idle(conn):
    # fresh seeded challenge: everything fine, agents have done nothing yet
    assert keys(check(conn)) == {"agents_idle"}


def test_detects_pending_migration_and_missing_rls(conn, tmp_path):
    for f in sorted((ROOT / "db" / "migrations").glob("*.sql")):
        (tmp_path / f.name).write_text("")
    (tmp_path / "9999_future.sql").write_text("")
    conn.execute("alter table public.tasks disable row level security")
    found = {f.key: f for f in check(conn, migrations_dir=tmp_path)}
    assert found["migrations_pending"].severity == "critical" and "9999_future" in found["migrations_pending"].text_ar
    assert found["rls_disabled"].severity == "critical" and "tasks" in found["rls_disabled"].text_ar


def test_detects_low_budget_stuck_tasks_failures_old_approvals(conn):
    a = conn.execute("select id, workspace_id from agents where code='A'").fetchone()
    b = conn.execute("select id from budgets where agent_id=%s", (a[0],)).fetchone()[0]
    # spend $95 of A's $100: reserve then consume through the real budget functions (as system)
    sys_p = conn.execute("select p.id from principals p join principal_roles r on r.principal_id=p.id "
                         "where r.role_code='system' limit 1").fetchone()[0]
    conn.execute("begin")
    conn.execute("set local role apc_app")
    conn.execute("select set_config('app.principal_id', %s, true)", (str(sys_p),))
    res = conn.execute("select reserve_budget(%s, 95, 'test spend', interval '1 hour')", (a[0],)).fetchone()[0]
    conn.execute("select consume_reservation(%s, 95, 'tooling', 'Vendor', 'test spend')", (res,))
    conn.execute("commit")
    for i in range(5):
        conn.execute("insert into tasks(agent_id,workspace_id,title,status,finished_at) "
                     "values (%s,%s,%s,'failed',now()-interval '1 hour')", (a[0], a[1], f"f{i}"))
    conn.execute("insert into tasks(agent_id,workspace_id,title,status,started_at) "
                 "values (%s,%s,'stuck','running',now()-interval '3 hours')", (a[0], a[1]))
    conn.execute("""insert into approval_requests(challenge_id,agent_id,workspace_id,request_type,requested_resource,
        business_justification,current_limitation,expected_cost_usd,expected_benefit_usd,expected_benefit,alternatives,
        risk_level,risk_assessment,expected_implementation_time,rejection_consequences,status,expires_at,created_at)
        select challenge_id,id,workspace_id,'tool','x','a justification long enough to pass','none',0,0,'none','[]',
               1,'low','1h','none','pending',now()+interval '2 days', now()-interval '2 days'
        from agents where code='A'""")
    found = {f.key: f for f in check(conn)}
    assert conn.execute("select budget_available(%s)", (b,)).fetchone()[0] == 5
    assert found["budget_low:A"].severity == "warning" and "5.00$" in found["budget_low:A"].text_ar
    assert "tasks_stuck:A" in found and "tasks_failing:A" in found and "approvals_waiting" in found
    assert "agents_idle" not in found                          # there was activity
    assert not any(k.endswith(":B") or k.endswith(":C") for k in found)


def test_backup_staleness(conn):
    assert "backup_stale" not in keys(check(conn))             # no backup history yet: nothing to compare
    record(conn, "backup", [], notified=False)
    assert "backup_stale" not in keys(check(conn))
    assert "backup_stale" in keys(check(conn, now=datetime.now(timezone.utc) + timedelta(hours=40)))


def test_health_history_is_append_only_and_hidden_from_agents(conn):
    record(conn, "monitor", [Finding("x", "warning", "نص")], notified=True)
    with pytest.raises(psycopg.Error):
        conn.execute("delete from ops_health_runs")
    agent_p = conn.execute("select id from principals where kind='agent' limit 1").fetchone()[0]
    conn.execute("begin")
    conn.execute("set local role apc_app")
    conn.execute("select set_config('app.principal_id', %s, true)", (str(agent_p),))
    assert conn.execute("select count(*) from ops_health_runs").fetchone()[0] == 0
    conn.execute("rollback")


def test_alert_deduplication():
    p = [Finding("budget_low:A", "warning", "x")]
    assert decide_alert([], None, NOW) is None                                  # healthy, nothing sent before
    assert decide_alert(p, None, NOW) == "problem"
    last = {"ok": False, "fingerprint": __import__("apc.ops.health", fromlist=["fingerprint"]).fingerprint(p),
            "checked_at": NOW}
    assert decide_alert(p, last, NOW + timedelta(hours=1)) is None              # same problem, no repeat
    assert decide_alert(p, last, NOW + timedelta(hours=13)) == "reminder"
    assert decide_alert(p + [Finding("rls_disabled", "critical", "y")], last, NOW + timedelta(hours=1)) == "problem"
    assert decide_alert([], last, NOW + timedelta(hours=1)) == "recovered"
    assert decide_alert([], {"ok": True, "fingerprint": "", "checked_at": NOW}, NOW) is None
    text = format_alert("problem", p + [Finding("rls_disabled", "critical", "y")], "staging")
    assert text.splitlines()[1].startswith("🔴")                                 # critical first


def run_monitor(dsn, *extra):
    env = {**os.environ, "MONITOR_DB_URL": dsn, "PYTHONPATH": str(ROOT / "src"), "TELEGRAM_BOT_TOKEN": "",
           "TELEGRAM_OWNER_USER_ID": ""}
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "monitor.py"), *extra], capture_output=True,
                          text=True, env=env, timeout=60)


def test_monitor_script_records_runs(database, conn):
    r = run_monitor(database.dsn)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "agents_idle" in r.stdout and "Telegram not configured" in r.stdout
    assert database.dsn.split("@")[0] not in r.stdout                         # no credentials echoed
    r = run_monitor(database.dsn, "--backup", "failure")
    assert r.returncode == 0 and "backup_failed" in r.stdout
    rows = conn.execute("select source, ok, notified from ops_health_runs order by checked_at").fetchall()
    assert rows == [("monitor", False, False), ("backup", False, False)]


def test_monitor_script_unreachable_database():
    r = run_monitor("postgresql://nobody:secret-pw@127.0.0.1:1/none")
    assert r.returncode == 1 and "Database unreachable" in r.stdout and "secret-pw" not in r.stdout


def test_agents_a_and_b_steer_clear_of_owner_field(conn):
    """D-041: A and B start away from Excel / Power BI / automation; C keeps B2B services."""
    rows = dict(conn.execute("select a.code, array_to_string(p.initial_focus, ' ') from agents a "
                             "join agent_profiles p on p.agent_id = a.id").fetchall())
    for code in ("A", "B"):
        assert not any(w in rows[code].lower() for w in ("excel", "power bi", "automation", "b2b")), rows[code]
    assert "b2b services" in rows["C"]
    from apc.runtime.prompts import COMMON_RULES
    # D-049 (2026-12-17): the owner gave full freedom; the rules now name the store brand and the win rule.
    assert "Full freedom" in COMMON_RULES and "store's name" in COMMON_RULES and "at least USD 500" in COMMON_RULES
