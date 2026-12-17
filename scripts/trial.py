#!/usr/bin/env python3
"""Start or inspect the owner-approved staging trial (D-043). STAGING ONLY.

  python scripts/trial.py start --hours 24 --per-agent 2 --total 6
  python scripts/trial.py status

`start` sets the staging challenge to active for the window and stores hard model-spend caps in
challenges.settings.trial; the model router refuses calls past either cap or after the window
ends, and the worker stops running agents after ends_at. Idempotent: a running trial is left as is.
Env: SUPABASE_STAGING_DB_URL
"""
from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timedelta, timezone

import psycopg
from psycopg.rows import dict_row


def connect():
    return psycopg.connect(os.environ["SUPABASE_STAGING_DB_URL"], row_factory=dict_row)


def status(conn) -> dict | None:
    ch = conn.execute("select id, name, status, starts_at, ends_at, settings->'trial' as trial "
                      "from challenges order by created_at desc limit 1").fetchone()
    if not ch:
        raise SystemExit("No challenge on staging")
    spend = conn.execute(
        "select a.code, coalesce(sum(u.cost_usd), 0) as spent, count(u.*) filter (where u.outcome='success') as calls "
        "from agents a left join model_usage u on u.agent_id = a.id and u.created_at >= coalesce(%s, now()) "
        "where a.challenge_id = %s group by a.code order by a.code",
        ((ch["trial"] or {}).get("start"), ch["id"])).fetchall()
    tasks = conn.execute("select t.status, count(*) as n from tasks t join agents a on a.id = t.agent_id "
                         "where a.challenge_id = %s group by t.status order by t.status", (ch["id"],)).fetchall()
    since = (ch["trial"] or {}).get("start")
    outcomes = conn.execute(
        "select u.outcome, coalesce(u.error_code,'') as err, count(*) as n from model_usage u join agents a on a.id=u.agent_id "
        "where a.challenge_id=%s and u.created_at >= coalesce(%s, now()) group by 1,2 order by 3 desc", (ch["id"], since)).fetchall()
    recent = conn.execute(
        "select a.code, t.task_type, t.status, t.attempts, left(coalesce(t.result::text,''), 300) as result, t.updated_at "
        "from tasks t join agents a on a.id=t.agent_id where a.challenge_id=%s order by t.updated_at desc limit 8",
        (ch["id"],)).fetchall()
    print(json.dumps({"model_call_outcomes": [dict(r) for r in outcomes], "recent_tasks": [dict(r) for r in recent]},
                     indent=2, default=str))
    print(json.dumps({"challenge": ch["name"], "status": ch["status"], "starts_at": str(ch["starts_at"]),
                      "ends_at": str(ch["ends_at"]), "trial": ch["trial"],
                      "model_spend_usd": {r["code"]: str(r["spent"]) for r in spend},
                      "successful_model_calls": {r["code"]: r["calls"] for r in spend},
                      "tasks": {r["status"]: r["n"] for r in tasks}}, indent=2, default=str))
    return ch


def stop(conn) -> None:
    """After a trial window: back to draft so the scheduler and daily report stop, and leftover queued
    tasks are cancelled. Spend and history stay. A running trial is never stopped here early."""
    ch = status(conn)
    now = datetime.now(timezone.utc)
    if ch["ends_at"] and ch["ends_at"] > now:
        print("The trial window has not ended; nothing changed.")
        return
    with conn.transaction():
        conn.execute("update tasks t set status='cancelled', blocked_reason='trial ended' from agents a "
                     "where a.id=t.agent_id and a.challenge_id=%s and t.status in ('queued','waiting_approval')", (ch["id"],))
        conn.execute("update challenges set status='draft' where id=%s", (ch["id"],))
    print("Trial closed: challenge back to draft, leftover tasks cancelled.")
    status(conn)


def start(conn, hours: int, per_agent: float, total: float, approved: str) -> None:
    ch = status(conn)
    now = datetime.now(timezone.utc)
    if ch["trial"] and ch["ends_at"] and ch["ends_at"] > now:
        print("A trial is already running; nothing changed.")
        return
    end = now + timedelta(hours=hours)
    trial = {"start": now.isoformat(), "end": end.isoformat(), "per_agent_usd": per_agent, "total_usd": total,
             "approved": approved}
    with conn.transaction():
        conn.execute("update challenges set status='active', starts_at=%s, ends_at=%s, "
                     "settings = settings || jsonb_build_object('trial', %s::jsonb) where id=%s",
                     (now, end, json.dumps(trial), ch["id"]))
    print(f"Trial started: {now.isoformat()} -> {end.isoformat()}")
    status(conn)


def launch(conn, days: int, approved: str) -> None:
    """The real competition (phase 8): active for `days`, no trial caps (the per-agent $100 budget
    and the $1.5 daily model cap still apply). Past trial settings are kept under past_trials."""
    ch = status(conn)
    now = datetime.now(timezone.utc)
    if ch["status"] == "active" and not ch["trial"] and ch["ends_at"] and ch["ends_at"] > now:
        print("The challenge is already running; nothing changed.")
        return
    end = now + timedelta(days=days)
    launch_info = {"at": now.isoformat(), "days": days, "approved": approved}
    with conn.transaction():
        conn.execute("update challenges set status='active', starts_at=%s, ends_at=%s, "
                     "settings = (settings - 'trial') || jsonb_build_object("
                     "'past_trials', coalesce(settings->'past_trials','[]'::jsonb) || "
                     "  coalesce(jsonb_build_array(settings->'trial'), '[]'::jsonb), "
                     "'launch', %s::jsonb) where id=%s",
                     (now, end, json.dumps(launch_info), ch["id"]))
    print(f"Challenge launched: {now.isoformat()} -> {end.isoformat()}")
    status(conn)


def main() -> None:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("start")
    s.add_argument("--hours", type=int, default=24)
    s.add_argument("--per-agent", type=float, default=2.0)
    s.add_argument("--total", type=float, default=6.0)
    s.add_argument("--approved", required=True, help="where the owner approved this trial")
    sub.add_parser("status")
    sub.add_parser("stop")
    la = sub.add_parser("launch")
    la.add_argument("--days", type=int, default=30)
    la.add_argument("--approved", required=True, help="where the owner approved the launch")
    a = p.parse_args()
    with connect() as conn:
        if a.cmd == "start":
            if not (0 < a.hours <= 48 and 0 < a.per_agent <= 2 and 0 < a.total <= 6):
                raise SystemExit("Outside what the owner approved (<=48h, <=$2 per agent, <=$6 total)")
            start(conn, a.hours, a.per_agent, a.total, a.approved)
        elif a.cmd == "launch":
            if a.days != 30:
                raise SystemExit("The approved competition runs 30 days")
            launch(conn, a.days, a.approved)
        elif a.cmd == "stop":
            stop(conn)
        else:
            status(conn)


if __name__ == "__main__":
    main()
