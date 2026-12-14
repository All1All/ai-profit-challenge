"""Postgres-backed task queue (FOR UPDATE SKIP LOCKED). Runs as the system principal."""
from __future__ import annotations

import json
from typing import Any
from uuid import UUID

from apc.db import Database


class TaskQueue:
    def __init__(self, db: Database, worker_id: str):
        self.db = db
        self.worker_id = worker_id
        self._system = db.system_principal()

    def claim_next(self, agent_id: UUID | str) -> dict[str, Any] | None:
        with self.db.session(self._system) as c:
            return c.execute(
                """update tasks t set status='running', locked_by=%s, locked_at=now(), started_at=coalesce(started_at, now()),
                          attempts = attempts + 1
                   where t.id = (select id from tasks
                                 where agent_id=%s and status='queued' and run_after <= now() and attempts < max_attempts
                                 order by priority, run_after, created_at
                                 for update skip locked limit 1)
                   returning t.*""", (self.worker_id, str(agent_id))).fetchone()

    def finish(self, task_id: UUID | str, status: str, result: dict[str, Any] | None = None,
               blocked_reason: str | None = None, retry_in_seconds: int | None = None) -> None:
        if status not in ("done", "failed", "blocked", "waiting_approval", "queued", "cancelled"):
            raise ValueError(status)
        with self.db.session(self._system) as c:
            if status == "queued":
                c.execute("update tasks set status='queued', locked_by=null, locked_at=null, "
                          "run_after = now() + make_interval(secs => %s), result=%s::jsonb where id=%s",
                          (retry_in_seconds or 60, json.dumps(result or {}, default=str), str(task_id)))
            elif status == "waiting_approval":
                # The request_approval tool already set the reason and request id.
                c.execute("update tasks set locked_by=null, locked_at=null, result=%s::jsonb where id=%s",
                          (json.dumps(result or {}, default=str), str(task_id)))
            else:
                c.execute("update tasks set status=%s, blocked_reason=%s, result=%s::jsonb, locked_by=null, locked_at=null, "
                          "finished_at = case when %s in ('done','failed','cancelled') then now() end where id=%s",
                          (status, blocked_reason, json.dumps(result or {}, default=str), status, str(task_id)))

    def requeue_stale(self, older_than_seconds: int) -> int:
        """Tasks left 'running' by a crashed or restarted worker go back to the queue (or fail when
        out of attempts). Returns how many were recovered."""
        with self.db.session(self._system) as c:
            rows = c.execute(
                """update tasks set status = case when attempts < max_attempts then 'queued' else 'failed' end,
                          finished_at = case when attempts < max_attempts then null else now() end,
                          locked_by = null, locked_at = null,
                          result = coalesce(result, '{}'::jsonb) || jsonb_build_object('recovered_from', locked_by)
                   where status = 'running' and locked_at < now() - make_interval(secs => %s)
                   returning id""", (older_than_seconds,)).fetchall()
        return len(rows)
