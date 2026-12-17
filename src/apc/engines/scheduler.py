"""Daily and weekly scheduler. Idempotent: every scheduled task carries scope.schedule_key and a
unique index makes repeated runs (cron every few minutes, restarts) create each task once.

Runs as the system principal. Only schedules while the challenge is 'active' or 'sustainability'.
Times are UTC; the day boundary for Saudi Arabia (UTC+3) is handled by the caller's clock choice.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any

from apc.engines.strategy import STALE_EXPERIMENT_DAYS

RUNNING_STATES = ("active", "sustainability")

DAILY_COMPETITOR = [
    # (key, task_type, priority, scope route or None, title, description)
    ("discovery", "research", 2, None, "Daily business work",
     "Review your snapshot (get_business_snapshot). Then do the single most valuable thing toward a verified sale today: "
     "research and score opportunities with evidence, select or reject them, build, market or sell. "
     "Record research, decisions and lessons. Queue follow-up tasks if needed."),
    ("experiments", "general", 3, "fast", "Daily experiment check",
     "List your running experiments. Close any that reached their target or clearly failed, with the observed value "
     "and the lesson. Do not start new spending without a hypothesis, a metric and a cap."),
    ("self_report", "finance", 4, "fast", "Daily self-report",
     "Write a short factual report of today's work: what you did, verified results only, money spent, blockers, "
     "and tomorrow's plan. Save it with remember (memory_type 'episodic', key 'report:<date>')."),
]
# D-045: the first trial showed agents idle most of the day (work only right after the daily tasks).
# Follow-up work sessions at these UTC hours (09:00, 13:00, 17:00 Riyadh), each created only when the
# agent has nothing queued or running, so they never pile up. The daily cap still bounds spend.
WORK_SESSION_HOURS_UTC = (6, 10, 14)
WORK_SESSION = ("work_session", "general", 3, None, "Follow-up work session",
                "Continue your plan. Read get_business_snapshot, then take the next concrete step toward a verified sale "
                "(build, publish, market or sell). If you are blocked waiting for the owner, say exactly what you wait "
                "for in memory and work on something that does not depend on it. Keep model spend small.")
WEEKLY_COMPETITOR = ("strategy_review", "general", 2, "strategy", "Weekly strategy review",
                     "Read get_business_snapshot. For every open project and running experiment decide: continue, "
                     "pivot or stop, based on verified numbers only. Stop what cannot reach profit in time "
                     "(stop_project, close_experiment). Check which skills limit you (identify_skill_gap). "
                     "Finish with update_strategy.")
DAILY_MANAGER = ("manager_report", "ops", 2, None, "Daily competition report",
                 "Write the daily report from verified data only: each agent's verified revenue, net profit, spend, "
                 "pending approvals, rule risks and anomalies. Do not do commercial work for any competitor.")


@dataclass
class ScheduleResult:
    created: list[str] = field(default_factory=list)
    maintenance: dict[str, Any] = field(default_factory=dict)


class Scheduler:
    def __init__(self, db):
        self.db = db
        self._system = db.system_principal()

    def _insert(self, c, agent: dict, key: str, spec: tuple, run_after: datetime, extra_scope: dict | None = None) -> bool:
        name, task_type, priority, route, title, desc = spec
        scope = {"schedule_key": key, **(extra_scope or {})}
        if route:
            scope["route"] = route
        row = c.execute(
            "insert into tasks(agent_id,workspace_id,title,description,task_type,priority,scope,run_after) "
            "values (%s,%s,%s,%s,%s,%s,%s::jsonb,%s) "
            "on conflict (agent_id, (scope ->> 'schedule_key')) where scope ? 'schedule_key' do nothing returning id",
            (agent["id"], agent["workspace_id"], title, desc, task_type, priority, json.dumps(scope), run_after)).fetchone()
        return row is not None

    def run(self, challenge_id: str, now: datetime | None = None) -> ScheduleResult:
        now = now or datetime.now(timezone.utc)
        today: date = now.date()
        iso = now.isocalendar()
        out = ScheduleResult()
        with self.db.session(self._system) as c:
            ch = c.execute("select status from challenges where id=%s", (challenge_id,)).fetchone()
            if ch is None or ch["status"] not in RUNNING_STATES:
                return out
            agents = c.execute("select id, workspace_id, code, kind from agents where challenge_id=%s and status='active' "
                               "order by code", (challenge_id,)).fetchall()
            for a in agents:
                if a["kind"] == "competitor":
                    for spec in DAILY_COMPETITOR:
                        key = f"daily:{spec[0]}:{today.isoformat()}"
                        if self._insert(c, a, key, spec, now):
                            out.created.append(f"{a['code']}:{key}")
                    busy = c.execute("select 1 from tasks where agent_id=%s and status in ('queued','running') limit 1",
                                     (a["id"],)).fetchone()
                    for h in WORK_SESSION_HOURS_UTC:
                        if now.hour >= h and not busy:
                            key = f"daily:{WORK_SESSION[0]}:{today.isoformat()}:{h:02d}"
                            if self._insert(c, a, key, WORK_SESSION, now):
                                out.created.append(f"{a['code']}:{key}")
                                busy = True
                    key = f"weekly:{WEEKLY_COMPETITOR[0]}:{iso.year}-W{iso.week:02d}"
                    if self._insert(c, a, key, WEEKLY_COMPETITOR, now):
                        out.created.append(f"{a['code']}:{key}")
                    stale = c.execute("select id, hypothesis from experiments where agent_id=%s and status='running' "
                                      "and started_at < %s - make_interval(days => %s)",
                                      (a["id"], now, STALE_EXPERIMENT_DAYS)).fetchall()
                    for e in stale:
                        key = f"experiment_review:{e['id']}:{today.isoformat()}"
                        spec = ("experiment_review", "general", 2, "fast", "Review a stale experiment",
                                f"Experiment {e['id']} ('{e['hypothesis']}') has run more than {STALE_EXPERIMENT_DAYS} days. "
                                "Close it with the result and the lesson, or explain in memory why it continues.")
                        if self._insert(c, a, key, spec, now, {"experiment_id": str(e["id"])}):
                            out.created.append(f"{a['code']}:{key}")
                else:
                    key = f"daily:{DAILY_MANAGER[0]}:{today.isoformat()}"
                    if self._insert(c, a, key, DAILY_MANAGER, now):
                        out.created.append(f"{a['code']}:{key}")

            # Platform maintenance (no model calls).
            out.maintenance["expired_items"] = c.execute("select expire_stale_items() as n").fetchone()["n"]
            yesterday = today - timedelta(days=1)
            posted = {}
            for a in agents:
                if a["kind"] == "competitor":
                    posted[a["code"]] = c.execute("select post_model_usage_to_ledger(%s,%s) as v",
                                                  (a["id"], yesterday)).fetchone()["v"]
            out.maintenance["model_usage_posted"] = {"day": yesterday.isoformat(), **posted}
        return out
