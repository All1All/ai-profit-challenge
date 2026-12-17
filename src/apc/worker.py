"""The platform's long-running worker: `python -m apc.worker`.

Each cycle:
  1. tasks left 'running' by a crashed worker go back to the queue;
  2. periodic jobs (scheduler, pending approvals to Telegram, daily report) every PERIODIC_EVERY;
  3. while the challenge is running, every active agent gets at most one task, in a fixed order,
     so no agent can starve the others; each competitor works inside its own Docker sandbox.
It sleeps when there was nothing to do and stops cleanly on SIGTERM/SIGINT (finishing the current task).

Environment: DATABASE_URL, APC_ASSUME_ROLE, ANTHROPIC_API_KEY, APC_SANDBOX (docker|none),
APC_SANDBOX_CONF_DIR, APC_SANDBOX_IMAGE, TELEGRAM_BOT_TOKEN, TELEGRAM_WEBHOOK_SECRET, TELEGRAM_OWNER_USER_ID,
APC_WORKER_ID.
"""
from __future__ import annotations

import logging
import os
import signal
import socket
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from apc.jobs import run_periodic
from apc.runtime.queue import TaskQueue
from apc.runtime.runner import AgentRunner

log = logging.getLogger("apc.worker")

PERIODIC_EVERY = timedelta(minutes=5)
STALE_AFTER = timedelta(minutes=30)
IDLE_SLEEP_S = 20
RUNNING = ("active", "sustainability")


@dataclass
class CycleResult:
    recovered: int = 0
    periodic: dict[str, Any] | None = None
    ran: list[tuple[str, str]] = field(default_factory=list)      # (agent code, task status)
    sandbox_errors: dict[str, str] = field(default_factory=dict)


class Worker:
    def __init__(self, db, runner: AgentRunner, queue: TaskQueue, *, sandboxes=None, bot=None, x_publisher=None):
        self.db, self.runner, self.queue, self.sandboxes, self.bot = db, runner, queue, sandboxes, bot
        self.x_publisher = x_publisher
        self._last_periodic: datetime | None = None
        self.stop = threading.Event()

    def _challenge(self) -> dict[str, Any] | None:
        with self.db.session(self.db.system_principal()) as c:
            return c.execute("select id, status, starts_at, ends_at from challenges order by created_at desc limit 1").fetchone()

    def _agents(self, challenge_id) -> list[dict[str, Any]]:
        with self.db.session(self.db.system_principal()) as c:
            return c.execute("select id, code, kind from agents where challenge_id=%s and status='active' "
                             "order by kind, code", (challenge_id,)).fetchall()   # competitors first, manager last

    def cycle(self, now: datetime | None = None) -> CycleResult:
        now = now or datetime.now(timezone.utc)
        out = CycleResult(recovered=self.queue.requeue_stale(int(STALE_AFTER.total_seconds())))
        ch = self._challenge()
        if ch is None:
            return out
        if self._last_periodic is None or now - self._last_periodic >= PERIODIC_EVERY:
            out.periodic = run_periodic(self.db, str(ch["id"]), self.bot, now, x_publisher=self.x_publisher)
            self._last_periodic = now
        if ch["status"] not in RUNNING:
            return out
        if (ch.get("starts_at") and now < ch["starts_at"]) or (ch["status"] == "active" and ch.get("ends_at") and now >= ch["ends_at"]):
            return out          # outside the challenge window: agents do not run
        for a in self._agents(ch["id"]):
            if self.stop.is_set():
                break
            agent_id = str(a["id"])
            if self.sandboxes is not None and a["kind"] == "competitor":
                try:
                    self.runner.sandbox_for[agent_id] = self.sandboxes.ensure(agent_id, a["code"])
                except Exception as e:  # noqa: BLE001 - one agent's sandbox problem must not stop the others
                    log.error("sandbox for agent %s unavailable: %s", a["code"], e)
                    out.sandbox_errors[a["code"]] = str(e)[:300]
                    self.runner.sandbox_for.pop(agent_id, None)
            outcome = self.runner.run_next(agent_id)
            if outcome is not None:
                out.ran.append((a["code"], outcome.status))
                log.info("agent %s task %s -> %s (%d steps)", a["code"], outcome.task_id, outcome.status, outcome.steps)
        return out

    def run_forever(self) -> None:
        log.info("worker started")
        while not self.stop.is_set():
            try:
                result = self.cycle()
                idle = not result.ran
            except Exception:  # noqa: BLE001 - log, back off, keep the platform running
                log.exception("worker cycle failed")
                idle = True
            if idle:
                self.stop.wait(IDLE_SLEEP_S)
        log.info("worker stopped")


def build_from_env() -> Worker:
    from pathlib import Path

    from apc.config import load_config
    from apc.db import Database
    from apc.engines import all_tools
    from apc.engines.skills import CapabilityEvaluator
    from apc.llm.anthropic_provider import AnthropicProvider
    from apc.llm.router import ModelRouter
    from apc.notify.telegram import ApprovalBot, TelegramClient, TelegramSettings
    from apc.sandbox.manager import SandboxManager
    from apc.tools.gateway import ToolGateway, ToolRegistry

    db = Database(os.environ["DATABASE_URL"], assume_role=os.environ.get("APC_ASSUME_ROLE", "false") == "true")
    router = ModelRouter(load_config(), db, {"anthropic": AnthropicProvider()})
    gateway = ToolGateway(ToolRegistry(all_tools(CapabilityEvaluator(db, router))))
    queue = TaskQueue(db, os.environ.get("APC_WORKER_ID") or f"worker@{socket.gethostname()}")
    runner = AgentRunner(db, router, gateway, queue)
    sandboxes = None
    if os.environ.get("APC_SANDBOX", "docker") == "docker":
        sandboxes = SandboxManager(db, conf_dir=Path(os.environ.get("APC_SANDBOX_CONF_DIR", "/var/lib/apc/proxy")),
                                   image=os.environ.get("APC_SANDBOX_IMAGE", "apc-agent-sandbox:latest"))
    bot = None
    if os.environ.get("TELEGRAM_BOT_TOKEN"):
        owner = os.environ.get("TELEGRAM_OWNER_USER_ID")
        bot = ApprovalBot(db, TelegramClient(os.environ["TELEGRAM_BOT_TOKEN"]),
                          TelegramSettings(os.environ.get("TELEGRAM_WEBHOOK_SECRET", ""), int(owner) if owner else None))
    from apc.engines.x_publisher import XClient, XCredentials, XPublisher
    x_creds = XCredentials.from_env()
    x_publisher = XPublisher(db, XClient(x_creds), os.environ.get("X_HANDLE")) if x_creds else None
    return Worker(db, runner, queue, sandboxes=sandboxes, bot=bot, x_publisher=x_publisher)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    worker = build_from_env()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: worker.stop.set())
    worker.run_forever()


if __name__ == "__main__":
    main()
