"""Model router: route -> model chain, daily spend caps, fallbacks, usage and cost tracking.

Every attempt (success, refusal, error, budget block) is written to `model_usage` as the
system principal; the daily ledger job posts the totals to the profit ledger.
"""
from __future__ import annotations

import json

import logging
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

from apc.config import ModelConfig, Route
from apc.db import Database
from apc.llm.types import LLMProvider, LLMRequest, LLMResponse, ProviderError, Usage

log = logging.getLogger(__name__)


class BudgetBlocked(Exception):
    """The agent reached its daily model spend cap."""


class BudgetExhausted(BudgetBlocked):
    """A competitor's own budget is used up (model costs are paid from it, decision D-016)."""


class RouteNotAllowed(Exception):
    """The route needs an approval the agent does not hold."""


class AllModelsFailed(Exception):
    pass


@dataclass
class AgentInfo:
    agent_id: UUID
    kind: str
    daily_cap_usd: Decimal
    budget_available_usd: Decimal | None = None   # None for agents without a budget (manager)


class ModelRouter:
    def __init__(self, config: ModelConfig, db: Database, providers: dict[str, LLMProvider]):
        self.config = config
        self.db = db
        self.providers = providers
        self._system = db.system_principal()

    # ------------------------------------------------------------------ helpers
    def _agent(self, agent_id: UUID | str) -> AgentInfo:
        with self.db.session(self._system) as c:
            row = c.execute(
                "select a.id, a.kind, b.daily_model_cap_usd, "
                "case when b.id is not null then budget_available(b.id) end as available from agents a "
                "left join budgets b on b.agent_id = a.id where a.id = %s", (str(agent_id),)).fetchone()
        if not row:
            raise LookupError(f"unknown agent {agent_id}")
        cap = row["daily_model_cap_usd"] if row["daily_model_cap_usd"] is not None else (
            self.config.manager_daily_cap_usd if row["kind"] == "manager" else self.config.default_daily_cap_usd)
        avail = Decimal(row["available"]) if row["available"] is not None else None
        return AgentInfo(row["id"], row["kind"], Decimal(cap), avail)

    def spend_today(self, agent_id: UUID | str) -> Decimal:
        with self.db.session(self._system) as c:
            return Decimal(c.execute("select model_spend_today(%s) as s", (str(agent_id),)).fetchone()["s"])

    def _record(self, agent_id, task_id, route: Route, model: str, provider: str, usage: Usage,
                cost: Decimal, latency_ms: int | None, outcome: str, error_code: str | None = None) -> None:
        with self.db.session(self._system) as c:
            c.execute(
                "insert into model_usage(agent_id,task_id,route,provider,model_id,input_tokens,output_tokens,"
                "cache_read_tokens,cache_write_tokens,cost_usd,latency_ms,outcome,error_code) "
                "values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (str(agent_id), str(task_id) if task_id else None, route.name, provider, model,
                 usage.input_tokens, usage.output_tokens, usage.cache_read_tokens, usage.cache_write_tokens,
                 cost, latency_ms, outcome, error_code))

    def _route_allowed(self, agent_id, route: Route) -> bool:
        if not route.requires_approval:
            return True
        with self.db.session(self._system) as c:
            return bool(c.execute("select agent_has_permission(%s, %s, 'action', 1::smallint) as ok",
                                  (str(agent_id), f"model:{route.name}")).fetchone()["ok"])

    def _check_trial_caps(self, agent_id, task_id, route: Route) -> Decimal | None:
        """Owner-set spending window (challenges.settings.trial): hard caps on model spend since `start`,
        per agent and for the whole challenge, and no calls after `end`."""
        with self.db.session(self._system) as c:
            row = c.execute(
                "select c.id as challenge_id, c.settings->'trial' as trial from agents a "
                "join challenges c on c.id = a.challenge_id where a.id = %s", (str(agent_id),)).fetchone()
            trial = row["trial"] if row else None
            if not trial:
                return None
            sums = c.execute(
                "select coalesce(sum(u.cost_usd) filter (where u.agent_id = %s), 0) as agent_spent, "
                "coalesce(sum(u.cost_usd), 0) as total_spent, now() > %s::timestamptz as ended "
                "from model_usage u join agents a on a.id = u.agent_id "
                "where a.challenge_id = %s and u.created_at >= %s::timestamptz",
                (str(agent_id), trial["end"], row["challenge_id"], trial["start"])).fetchone()
        reason = None
        if sums["ended"]:
            reason = ("trial_ended", f"trial window ended at {trial['end']}")
        elif Decimal(sums["agent_spent"]) >= Decimal(str(trial["per_agent_usd"])):
            reason = ("trial_agent_cap", f"trial cap reached: agent spent {sums['agent_spent']} of {trial['per_agent_usd']} USD")
        elif Decimal(sums["total_spent"]) >= Decimal(str(trial["total_usd"])):
            reason = ("trial_total_cap", f"trial cap reached: all agents spent {sums['total_spent']} of {trial['total_usd']} USD")
        if reason:
            self._record(agent_id, task_id, route, route.model, "none", Usage(), Decimal(0), None, "budget_blocked", reason[0])
            raise BudgetBlocked(reason[1])
        return min(Decimal(str(trial["per_agent_usd"])) - Decimal(sums["agent_spent"]),
                   Decimal(str(trial["total_usd"])) - Decimal(sums["total_spent"]))

    # ------------------------------------------------------------------ public
    def call(self, *, agent_id: UUID | str, route: str, system: str, messages: list[dict[str, Any]],
             tools: list[dict[str, Any]] | None = None, server_tools: list[dict[str, Any]] | None = None,
             task_id: UUID | str | None = None) -> LLMResponse:
        r = self.config.route(route)
        if not self._route_allowed(agent_id, r):
            raise RouteNotAllowed(f"route {route!r} requires owner approval (permission model:{route})")
        agent = self._agent(agent_id)
        if agent.budget_available_usd is not None and agent.budget_available_usd <= 0:
            self._record(agent_id, task_id, r, r.model, "none", Usage(), Decimal(0), None, "budget_blocked", "budget_exhausted")
            raise BudgetExhausted(f"budget exhausted: available {agent.budget_available_usd} USD "
                                  "(model costs are paid from the agent budget)")
        trial_headroom = self._check_trial_caps(agent_id, task_id, r)
        spent = self.spend_today(agent_id)
        if spent >= agent.daily_cap_usd:
            self._record(agent_id, task_id, r, r.model, "none", Usage(), Decimal(0), None, "budget_blocked", "daily_cap")
            raise BudgetBlocked(f"daily model cap reached: spent {spent} of {agent.daily_cap_usd} USD")
        headroom = agent.daily_cap_usd - spent
        if trial_headroom is not None:
            headroom = min(headroom, trial_headroom)
        if agent.budget_available_usd is not None:
            headroom = min(headroom, agent.budget_available_usd)
        # Rough prompt size (chars/3 overestimates tokens for English/JSON) so one call cannot overshoot a cap.
        prompt_tokens = len(json.dumps([system, messages, tools or []], default=str)) // 3

        errors: list[str] = []
        for model_id in r.chain:
            pricing = self.config.pricing(model_id)
            provider = self.providers.get(pricing.provider)
            if provider is None:
                errors.append(f"{model_id}: provider {pricing.provider} not configured")
                continue
            max_tokens = _max_tokens_within(headroom, prompt_tokens, pricing, r.max_tokens)
            if max_tokens < MIN_OUTPUT_TOKENS:
                self._record(agent_id, task_id, r, model_id, "none", Usage(), Decimal(0), None, "budget_blocked", "cap_headroom")
                raise BudgetBlocked(f"not enough model budget left for a {model_id} call (headroom {headroom:.4f} USD)")
            req = LLMRequest(model=model_id, system=system, messages=messages, max_tokens=max_tokens,
                             effort=r.effort, tools=list(tools or []), server_tools=list(server_tools or []),
                             server_side_fallback=pricing.server_side_fallback)
            started = time.monotonic()
            try:
                resp = provider.complete(req)
            except ProviderError as e:
                latency = int((time.monotonic() - started) * 1000)
                self._record(agent_id, task_id, r, model_id, pricing.provider, Usage(), Decimal(0), latency, "error", e.code)
                errors.append(f"{model_id}: {e}")
                if not e.retryable:
                    raise
                log.warning("model %s failed (%s); trying next in chain", model_id, e)
                continue
            latency = int((time.monotonic() - started) * 1000)
            served = resp.model or model_id
            served_pricing = self.config.models.get(served, pricing)
            u = resp.usage
            cost = served_pricing.cost(u.input_tokens, u.output_tokens, u.cache_read_tokens, u.cache_write_tokens)
            if resp.stop_reason == "refusal":
                outcome = "refusal"
            elif served != r.model:
                outcome = "fallback"
            else:
                outcome = "success"
            self._record(agent_id, task_id, r, served, pricing.provider, u, cost, latency, outcome, resp.refusal_category)
            return resp
        raise AllModelsFailed("; ".join(errors))


MIN_OUTPUT_TOKENS = 1024


def _max_tokens_within(headroom: Decimal, prompt_tokens: int, pricing, route_max: int) -> int:
    """Largest max_tokens whose worst-case cost (prompt + full output) stays inside the headroom."""
    per_in = pricing.input_per_mtok / Decimal(1_000_000)
    per_out = pricing.output_per_mtok / Decimal(1_000_000)
    left = headroom - prompt_tokens * per_in
    if left <= 0:
        return 0
    return int(min(Decimal(route_max), left / per_out))
