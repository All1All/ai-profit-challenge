"""Business optimisation: a verified-data snapshot and strategy updates.

The weekly strategy review (see scheduler) asks the agent to read the snapshot, stop or pivot
weak projects and experiments, and record its updated strategy. Every number in the snapshot
comes from the database (verified sales, ledger, experiments), never from the agent's claims.
"""
from __future__ import annotations

import json
from typing import Any
from uuid import UUID

from apc.runtime.owner_setup import OWNER_SETUP_NOTE, awaiting_owner_setup
from apc.tools.base import ToolContext, ToolResult, ToolSpec, schema
from apc.tools.builtin import S, _json, _one, _rows

STALE_EXPERIMENT_DAYS = 14
def business_snapshot(db, principal: UUID, agent_id: UUID | str) -> dict[str, Any]:
    aid = str(agent_id)
    with db.session(principal) as c:
        fin = c.execute("select * from agent_financial_summary where agent_id=%s", (aid,)).fetchone() or {}
        opp = c.execute("select status, count(*) as n, max(total_score) as best_score from opportunities "
                        "where agent_id=%s group by status", (aid,)).fetchall()
        projects = c.execute("select id, name, status, created_at from projects where agent_id=%s "
                             "and status not in ('stopped','completed') order by created_at", (aid,)).fetchall()
        exps = c.execute("select id, hypothesis, status, budget_cap_usd, experiment_spend(id) as spent_usd, started_at, "
                         "(status='running' and started_at < now() - make_interval(days => %s)) as stale "
                         "from experiments where agent_id=%s and (status='running' or ended_at > now() - interval '7 days')",
                         (STALE_EXPERIMENT_DAYS, aid)).fetchall()
        skills = c.execute("select skill_code, status, effective_proficiency, capability_roi from agent_skill_library "
                           "where agent_id=%s", (aid,)).fetchall()
        pending = c.execute("select count(*) as n from approval_requests where agent_id=%s and status='pending'", (aid,)).fetchone()
        owner_setup = awaiting_owner_setup(c, aid)
        products = c.execute("select name, price_usd, status, checkout_url from agent_products where agent_id=%s "
                             "order by created_at desc limit 10", (aid,)).fetchall()
    keys = ("collected_revenue_usd", "net_profit_usd", "model_usage_usd", "operating_expenses_usd", "mrr_usd",
            "budget_available_usd", "paying_customers")
    return {"financials": {k: fin.get(k) for k in keys if k in fin},
            "opportunities_by_status": opp, "open_projects": projects, "recent_experiments": exps,
            "skills": skills, "pending_approvals": pending["n"] if pending else 0,
            "products": products,
            "approved_awaiting_owner_setup": {"note": OWNER_SETUP_NOTE, "requests": owner_setup} if owner_setup else None}


def get_business_snapshot(ctx: ToolContext, a: dict) -> ToolResult:
    return ToolResult(_json(business_snapshot(ctx.db, ctx.principal_id, ctx.agent_id)))


def update_strategy(ctx: ToolContext, a: dict) -> ToolResult:
    row = _one(ctx, "update agent_profiles set current_strategy=%s, current_objectives=%s::jsonb, updated_at=now() "
                    "where agent_id=%s returning agent_id",
               (a["strategy"], json.dumps(a["objectives"]), str(ctx.agent_id)))
    if row is None:
        return ToolResult("Profile not found.", is_error=True)
    _rows(ctx, "insert into agent_memory(agent_id,workspace_id,memory_type,content,importance) "
               "values (%s,%s,'reflection',%s,4) returning id",
          (str(ctx.agent_id), str(ctx.workspace_id), f"Strategy updated: {a['strategy']} Reason: {a['reason']}"))
    return ToolResult(_json({"updated": True}))


def stop_project(ctx: ToolContext, a: dict) -> ToolResult:
    row = _one(ctx, "update projects set status='stopped', stop_reason=%s where id=%s and agent_id=%s "
                    "and status not in ('stopped','completed') returning id, name",
               (a["reason"], a["project_id"], str(ctx.agent_id)))
    if row is None:
        return ToolResult("Project not found or already closed.", is_error=True)
    return ToolResult(_json({**row, "status": "stopped"}))


def reinvest_profit(ctx: ToolContext, a: dict) -> ToolResult:
    row = _one(ctx, "select reinvest_profit(%s,%s,%s) as remaining", (str(ctx.agent_id), a["amount_usd"], a["reason"]))
    return ToolResult(_json({"reinvested_usd": a["amount_usd"], "remaining_headroom_usd": row["remaining"]}))


def strategy_tools() -> list[ToolSpec]:
    return [
        ToolSpec("get_business_snapshot",
                 "Verified snapshot: revenue, net profit, costs, open projects, experiments (stale ones flagged), skills.",
                 schema({}), get_business_snapshot),
        ToolSpec("update_strategy", "Record your current strategy and 1-5 concrete objectives, with the evidence-based reason.",
                 schema({"strategy": S, "objectives": {"type": "array", "items": S, "minItems": 1, "maxItems": 5},
                         "reason": S}), update_strategy),
        ToolSpec("stop_project", "Stop a project that the evidence says will not reach profit in time.",
                 schema({"project_id": S, "reason": S}), stop_project),
        ToolSpec("reinvest_profit",
                 "Move verified net profit into your budget: up to 50% of verified net profit in total without approval. "
                 "For more, use request_approval with request_type 'revenue_reinvestment'.",
                 schema({"amount_usd": {"type": "number", "exclusiveMinimum": 0, "maximum": 10000}, "reason": S}),
                 reinvest_profit, risk_level=2, rate_limit_per_hour=10),
    ]
