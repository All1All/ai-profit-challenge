"""Agent runner: one task through a manual tool loop with hard limits.

Loop: model call -> (tool calls through the gateway)* -> final answer. Limits: max steps per
task, daily model spend cap (router), and pause when a tool puts the task in waiting_approval.
Assistant content is appended unchanged so thinking blocks stay valid across turns.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from apc.db import Database
from apc.llm.router import AllModelsFailed, BudgetBlocked, BudgetExhausted, ModelRouter, RouteNotAllowed
from apc.llm.types import ProviderError
from apc.runtime import prompts
from apc.runtime.owner_setup import awaiting_owner_setup
from apc.runtime.queue import TaskQueue
from apc.tools.base import Sandbox, ToolContext
from apc.tools.gateway import ToolGateway

log = logging.getLogger(__name__)

WEB_SERVER_TOOLS = [
    {"type": "web_search_20260318", "name": "web_search", "max_uses": 5},
    {"type": "web_fetch_20260318", "name": "web_fetch", "max_uses": 5},
]

SCOPE_ROUTES = ("strategy", "worker", "coding", "fast")   # never 'escalation' (needs owner approval)


@dataclass
class RunOutcome:
    task_id: UUID
    status: str
    steps: int
    summary: str


class AgentRunner:
    def __init__(self, db: Database, router: ModelRouter, gateway: ToolGateway, queue: TaskQueue, *,
                 max_steps: int = 20, sandbox_for: dict[str, Sandbox] | None = None):
        self.db, self.router, self.gateway, self.queue = db, router, gateway, queue
        self.max_steps = max_steps
        self.sandbox_for = sandbox_for or {}

    def _load(self, agent_id: str, principal: UUID) -> tuple[dict, dict, dict | None, list, list]:
        with self.db.session(principal) as c:
            agent = c.execute("select * from agents where id=%s", (agent_id,)).fetchone()
            profile = c.execute("select * from agent_profiles where agent_id=%s", (agent_id,)).fetchone()
            budget = c.execute("select * from agent_financial_summary where agent_id=%s", (agent_id,)).fetchone()
            memories = c.execute("select memory_type, content from agent_memory where agent_id=%s "
                                 "and (expires_at is null or expires_at > now()) "
                                 "order by importance desc, created_at desc limit 12", (agent_id,)).fetchall()
            shared = c.execute("select title from shared_knowledge where status='approved' and challenge_id=%s "
                               "order by reviewed_at desc limit 20", (agent["challenge_id"],)).fetchall()
        return agent, profile, budget, memories, shared

    def _route_for(self, agent: dict[str, Any], task: dict[str, Any]) -> str:
        """Managers always use the manager route. A task may ask for a cheaper or stronger route in
        scope.route (scheduler: 'fast' for checks, 'strategy' for weekly reviews), but never escalation."""
        if agent["kind"] == "manager":
            return "manager"
        requested = (task.get("scope") or {}).get("route")
        if requested in SCOPE_ROUTES:
            return requested
        return self.router.config.task_type_routes.get(task["task_type"], "worker")

    def run_next(self, agent_id: UUID | str) -> RunOutcome | None:
        task = self.queue.claim_next(agent_id)
        if task is None:
            return None
        return self.run_task(task)

    def run_task(self, task: dict[str, Any]) -> RunOutcome:
        agent_id = str(task["agent_id"])
        principal = self.db.principal_for_agent(agent_id)
        agent, profile, budget, memories, shared = self._load(agent_id, principal)
        ctx = ToolContext(agent_id=UUID(agent_id), principal_id=principal, workspace_id=agent["workspace_id"],
                          challenge_id=agent["challenge_id"], db=self.db, task_id=task["id"],
                          project_id=task.get("project_id"), sandbox=self.sandbox_for.get(agent_id))
        tools = self.gateway.tools_for(ctx, agent["kind"])
        tool_defs = [t.api_definition() for t in tools]
        with self.db.session(principal) as c:
            web_ok = c.execute("select agent_has_permission(%s,'tool:web_research','tool',1::smallint) as ok",
                               (agent_id,)).fetchone()["ok"]
        server_tools = WEB_SERVER_TOOLS if web_ok else []
        route = self._route_for(agent, task)

        with self.db.session(principal) as c:
            owner_setup = awaiting_owner_setup(c, agent_id) if agent["kind"] == "competitor" else []
        system = prompts.system_prompt(agent, profile)
        messages: list[dict[str, Any]] = [{"role": "user", "content": prompts.task_message(
            task, budget=budget, memories=memories, shared=shared, strategy=profile.get("current_strategy"),
            now_iso=datetime.now(timezone.utc).isoformat(timespec="seconds"), owner_setup=owner_setup)}]

        steps = 0
        while True:
            if steps >= self.max_steps:
                self.queue.finish(task["id"], "blocked", {"steps": steps}, blocked_reason="step limit reached")
                return RunOutcome(task["id"], "blocked", steps, "step limit reached")
            steps += 1
            try:
                resp = self.router.call(agent_id=agent_id, route=route, system=system, messages=messages,
                                        tools=tool_defs, server_tools=server_tools, task_id=task["id"])
            except BudgetExhausted as e:
                # Only an owner-approved budget increase can unblock this.
                self.queue.finish(task["id"], "blocked", {"reason": str(e)}, blocked_reason="budget exhausted")
                return RunOutcome(task["id"], "blocked", steps, str(e))
            except BudgetBlocked as e:
                # Retry tomorrow-ish; the task is not the agent's fault.
                self.queue.finish(task["id"], "queued", {"reason": str(e)}, retry_in_seconds=6 * 3600)
                return RunOutcome(task["id"], "queued", steps, str(e))
            except (RouteNotAllowed, AllModelsFailed, ProviderError) as e:
                log.error("task %s model failure: %s", task["id"], e)
                status = "queued" if task["attempts"] < task["max_attempts"] else "failed"
                self.queue.finish(task["id"], status, {"error": str(e)}, retry_in_seconds=900)
                return RunOutcome(task["id"], status, steps, str(e))

            messages.append({"role": "assistant", "content": resp.content})

            if resp.stop_reason == "refusal":
                self.queue.finish(task["id"], "failed", {"refusal": resp.refusal_category})
                return RunOutcome(task["id"], "failed", steps, f"model refused ({resp.refusal_category})")
            if resp.stop_reason == "pause_turn":
                continue
            if resp.stop_reason == "max_tokens":
                messages.append({"role": "user", "content": "Your reply was cut off. Continue concisely."})
                continue
            uses = resp.tool_uses()
            if resp.stop_reason != "tool_use" or not uses:
                summary = resp.text()
                self.queue.finish(task["id"], "done", {"summary": summary, "steps": steps})
                return RunOutcome(task["id"], "done", steps, summary)

            results, paused = [], None
            for u in uses:
                r = self.gateway.execute(ctx, u["name"], u.get("input") or {})
                block = {"type": "tool_result", "tool_use_id": u["id"], "content": r.content}
                if r.is_error:
                    block["is_error"] = True
                results.append(block)
                if r.task_state == "waiting_approval":
                    paused = r
            messages.append({"role": "user", "content": results})   # all results in ONE user message
            if paused is not None:
                self.queue.finish(task["id"], "waiting_approval", {"approval_request_id": paused.approval_request_id,
                                                                    "steps": steps})
                return RunOutcome(task["id"], "waiting_approval", steps, "waiting for owner approval")
