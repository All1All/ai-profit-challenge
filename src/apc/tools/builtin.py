"""Built-in platform tools available to agents (subject to permissions).

All database writes run as the agent's own principal, so Row Level Security applies even if a
handler has a bug. Web research uses provider-hosted server tools (see runtime.runner).
"""
from __future__ import annotations

import json
from typing import Any

from apc.engines.market_guard import REFUSAL, off_market
from apc.tools.base import ToolContext, ToolResult, ToolSpec, schema

S = {"type": "string"}
NS = {"type": ["string", "null"]}
I = lambda lo, hi: {"type": "integer", "minimum": lo, "maximum": hi}  # noqa: E731
MARKET = {"type": "string", "enum": ["SA", "GLOBAL", "BOTH"],
          "description": "SA = Saudi Arabia (KSA), GLOBAL = worldwide, BOTH = Saudi Arabia and worldwide"}


def _rows(ctx: ToolContext, sql: str, args: tuple) -> list[dict[str, Any]]:
    with ctx.db.session(ctx.principal_id) as c:
        return c.execute(sql, args).fetchall()


def _one(ctx: ToolContext, sql: str, args: tuple) -> dict[str, Any] | None:
    rows = _rows(ctx, sql, args)
    return rows[0] if rows else None


def _json(obj: Any) -> str:
    return json.dumps(obj, default=str, ensure_ascii=False)


# ------------------------------------------------------------------ memory
def remember(ctx: ToolContext, a: dict) -> ToolResult:
    if a["key"]:
        row = _one(ctx, "insert into agent_memory(agent_id,workspace_id,memory_type,key,content,importance) "
                        "values (%s,%s,%s,%s,%s,%s) on conflict (agent_id,key) where key is not null "
                        "do update set content=excluded.content, importance=excluded.importance, memory_type=excluded.memory_type "
                        "returning id",
                   (str(ctx.agent_id), str(ctx.workspace_id), a["memory_type"], a["key"], a["content"], a["importance"]))
    else:
        row = _one(ctx, "insert into agent_memory(agent_id,workspace_id,memory_type,content,importance) "
                        "values (%s,%s,%s,%s,%s) returning id",
                   (str(ctx.agent_id), str(ctx.workspace_id), a["memory_type"], a["content"], a["importance"]))
    return ToolResult(_json({"memory_id": row["id"]}))


def recall(ctx: ToolContext, a: dict) -> ToolResult:
    q = a["query"]
    rows = _rows(ctx, "select memory_type, key, content, importance, created_at from agent_memory "
                      "where agent_id=%s and (expires_at is null or expires_at > now()) "
                      "and (%s::text is null or content ilike '%%' || %s || '%%' or key ilike '%%' || %s || '%%') "
                      "order by importance desc, created_at desc limit %s",
                 (str(ctx.agent_id), q, q, q, a["limit"]))
    return ToolResult(_json(rows))


# ------------------------------------------------------------------ discovery
SCORE_FIELDS = ["demand", "willingness_to_pay", "competition", "entry_barriers", "startup_cost", "time_to_revenue",
                "margin", "recurring", "scalability", "skill_fit", "legal_platform", "risk"]


def record_opportunity(ctx: ToolContext, a: dict) -> ToolResult:
    if off_market(a["title"], a["description"], a["business_model"]):
        return ToolResult(REFUSAL, is_error=True)
    cols = ", ".join(f"score_{f}" for f in SCORE_FIELDS)
    vals = [a["scores"][f] for f in SCORE_FIELDS]
    row = _one(ctx, f"insert into opportunities(agent_id,workspace_id,title,description,market,business_model,"
                    f"realistic_customers_30d,{cols}) values (%s,%s,%s,%s,%s,%s,%s,{', '.join(['%s'] * 12)}) "
                    "returning id, total_score",
               (str(ctx.agent_id), str(ctx.workspace_id), a["title"], a["description"], a["market"],
                a["business_model"], a["realistic_customers_30d"], *vals))
    return ToolResult(_json(row))


def record_research(ctx: ToolContext, a: dict) -> ToolResult:
    row = _one(ctx, "insert into market_research(agent_id,workspace_id,opportunity_id,topic,market,source_url,source_type,"
                    "summary,confidence,shareable) values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) returning id",
               (str(ctx.agent_id), str(ctx.workspace_id), a["opportunity_id"], a["topic"], a["market"], a["source_url"],
                a["source_type"], a["summary"], a["confidence"], a["shareable"]))
    # evidence_count on the opportunity is maintained by a database trigger.
    return ToolResult(_json(row))


# ------------------------------------------------------------------ work
def create_task(ctx: ToolContext, a: dict) -> ToolResult:
    row = _one(ctx, "insert into tasks(agent_id,workspace_id,project_id,parent_task_id,title,description,task_type,priority) "
                    "values (%s,%s,%s,%s,%s,%s,%s,%s) returning id",
               (str(ctx.agent_id), str(ctx.workspace_id), a["project_id"], str(ctx.task_id) if ctx.task_id else None,
                a["title"], a["description"], a["task_type"], a["priority"]))
    return ToolResult(_json(row))


def create_project(ctx: ToolContext, a: dict) -> ToolResult:
    row = _one(ctx, "insert into projects(agent_id,workspace_id,opportunity_id,name,description,business_model) "
                    "values (%s,%s,%s,%s,%s,%s) returning id",
               (str(ctx.agent_id), str(ctx.workspace_id), a["opportunity_id"], a["name"], a["description"], a["business_model"]))
    return ToolResult(_json(row))


def get_budget_status(ctx: ToolContext, a: dict) -> ToolResult:
    fin = _one(ctx, "select * from agent_financial_summary where agent_id=%s", (str(ctx.agent_id),))
    spend = _one(ctx, "select model_spend_today(%s) as model_spend_today_usd", (str(ctx.agent_id),))
    return ToolResult(_json({**(fin or {}), **(spend or {})}))


def competition_overview(ctx: ToolContext, a: dict) -> ToolResult:
    """Manager only: verified numbers for every agent, read through RLS (no write access)."""
    agents = _rows(ctx, "select a.code, a.name, a.status, f.* from agents a "
                        "left join agent_financial_summary f on f.agent_id = a.id "
                        "where a.challenge_id = %s and a.kind = 'competitor' order by a.code", (str(ctx.challenge_id),))
    for row in agents:
        row.update(_one(ctx, "select model_spend_today(%s) as model_spend_today_usd", (str(row["agent_id"]),)) or {}
                   if row.get("agent_id") else {})
    tasks = _rows(ctx, "select a.code, t.status, count(*) as n from tasks t join agents a on a.id = t.agent_id "
                       "where a.challenge_id = %s group by a.code, t.status order by a.code, t.status", (str(ctx.challenge_id),))
    opps = _rows(ctx, "select a.code, o.status, count(*) as n from opportunities o join agents a on a.id = o.agent_id "
                      "where a.challenge_id = %s group by a.code, o.status order by a.code, o.status", (str(ctx.challenge_id),))
    pending = _one(ctx, "select count(*) as n from approval_requests where challenge_id = %s and status = 'pending'",
                   (str(ctx.challenge_id),))
    return ToolResult(_json({"agents": agents, "tasks_by_status": tasks, "opportunities_by_status": opps,
                             "pending_approvals": (pending or {}).get("n", 0),
                             "note": "Only verified, collected revenue counts. Rows you cannot see are hidden by policy."}))


# ------------------------------------------------------------------ approvals
APPROVAL_TYPES = ["budget_increase", "paid_subscription", "credential_access", "financial_commitment", "contract",
                  "high_risk_action", "production_change", "policy_exception", "tool", "skill", "permission",
                  "revenue_reinvestment"]


def request_approval(ctx: ToolContext, a: dict) -> ToolResult:
    row = _one(ctx, """insert into approval_requests(challenge_id,agent_id,workspace_id,request_type,requested_resource,
                       requested_permission_code,requested_duration,business_justification,current_limitation,
                       expected_cost_usd,expected_benefit_usd,expected_benefit,alternatives,risk_level,risk_assessment,
                       expected_implementation_time,rejection_consequences,opportunity_id)
                       values (%s,%s,%s,%s,%s,%s,make_interval(days => %s),%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s) returning id, expected_roi""",
               (str(ctx.challenge_id), str(ctx.agent_id), str(ctx.workspace_id), a["request_type"], a["requested_resource"],
                a["requested_permission_code"], a["duration_days"] or 7, a["business_justification"],
                a["current_limitation"], a["expected_cost_usd"], a["expected_benefit_usd"], a["expected_benefit"],
                json.dumps(a["alternatives"]), a["risk_level"], a["risk_assessment"],
                a["expected_implementation_time"], a["rejection_consequences"], a["opportunity_id"]))
    req = row["id"]
    if a["block_current_task"] and ctx.task_id:
        _rows(ctx, "update tasks set status='waiting_approval', blocked_reason=%s, approval_request_id=%s "
                   "where id=%s and agent_id=%s returning id",
              (f"waiting for approval {req}", req, str(ctx.task_id), str(ctx.agent_id)))
        return ToolResult(_json({"approval_request_id": req, "status": "pending", "expected_roi": row["expected_roi"],
                                 "note": "This task is paused until the owner decides. Continue other work."}),
                          task_state="waiting_approval", approval_request_id=req)
    return ToolResult(_json({"approval_request_id": req, "status": "pending", "expected_roi": row["expected_roi"]}),
                      approval_request_id=req)


def propose_shared_knowledge(ctx: ToolContext, a: dict) -> ToolResult:
    row = _one(ctx, "insert into shared_knowledge(challenge_id,contributed_by_agent,category,title,content,source_urls) "
                    "values (%s,%s,%s,%s,%s,%s) returning id, status",
               (str(ctx.challenge_id), str(ctx.agent_id), a["category"], a["title"], a["content"], a["source_urls"]))
    return ToolResult(_json(row))


# ------------------------------------------------------------------ sandbox
def sandbox_exec(ctx: ToolContext, a: dict) -> ToolResult:
    if ctx.sandbox is None:
        return ToolResult("No sandbox is attached to this agent.", is_error=True)
    out = ctx.sandbox.exec(a["command"], timeout_s=a["timeout_s"])
    return ToolResult(_json(out), is_error=out.get("exit_code", 1) != 0)


def builtin_tools() -> list[ToolSpec]:
    both = ("competitor", "manager")
    return [
        ToolSpec("remember", "Save a fact, lesson or plan to your private long-term memory. Use a stable key to overwrite.",
                 schema({"memory_type": {"type": "string", "enum": ["episodic", "semantic", "procedural", "reflection"]},
                         "content": S, "importance": I(1, 5), "key": NS}), remember, agent_kinds=both),
        ToolSpec("recall", "Search your private memory (most important first). query may be null to list top memories.",
                 schema({"query": NS, "limit": I(1, 50)}), recall, agent_kinds=both),
        ToolSpec("record_opportunity",
                 "Record a business opportunity with 0-10 scores (10 = most favourable, e.g. low competition = 10). "
                 "realistic_customers_30d must be a realistic count, not market size.",
                 schema({"title": S, "description": S, "market": MARKET, "business_model": S,
                         "realistic_customers_30d": I(0, 100000),
                         "scores": schema({f: I(0, 10) for f in SCORE_FIELDS})}), record_opportunity),
        ToolSpec("record_research", "Store market research evidence, optionally linked to an opportunity.",
                 schema({"topic": S, "market": MARKET, "summary": S, "source_url": NS,
                         "source_type": {"type": "string", "enum": ["web", "marketplace", "interview", "survey", "dataset", "experiment", "other"]},
                         "confidence": I(1, 5), "opportunity_id": NS, "shareable": {"type": "boolean"}}), record_research),
        ToolSpec("create_task", "Queue a follow-up task for yourself.",
                 schema({"title": S, "description": S, "project_id": NS, "priority": I(1, 5),
                         "task_type": {"type": "string", "enum": ["research", "build", "marketing", "sales", "delivery",
                                                                  "learning", "finance", "ops", "general"]}}),
                 create_task, agent_kinds=both),
        ToolSpec("create_project", "Start a project for a selected opportunity.",
                 schema({"name": S, "description": S, "business_model": S, "opportunity_id": NS}), create_project),
        ToolSpec("competition_overview",
                 "Read-only: verified revenue, profit, budget, today's model spend, task and opportunity counts for every "
                 "competing agent, plus pending approvals. Use it before writing any report.",
                 schema({}), competition_overview, agent_kinds=("manager",)),
        ToolSpec("get_budget_status", "Your verified financial summary, available budget and today's model spend.",
                 schema({}), get_budget_status),
        ToolSpec("request_approval",
                 "Ask the owner for anything outside your permissions or budget. All fields are mandatory and specific. "
                 "For budget_increase or revenue_reinvestment: first analyse the opportunity (at least 2 research records), "
                 "then give its opportunity_id, expected_cost_usd and expected_benefit_usd; the owner sees the expected ROI. "
                 "For credential_access, paid_subscription, financial_commitment or contract: approval only records the "
                 "decision; the owner then sets it up himself in his own name, which takes time. Until you are told it "
                 "is ready, work on things that do not depend on it.",
                 schema({"request_type": {"type": "string", "enum": APPROVAL_TYPES}, "requested_resource": S,
                         "requested_permission_code": NS, "duration_days": {"type": ["integer", "null"], "minimum": 1, "maximum": 30},
                         "business_justification": S, "current_limitation": S, "expected_cost_usd": {"type": "number", "minimum": 0},
                         "expected_benefit_usd": {"type": ["number", "null"], "minimum": 0}, "expected_benefit": S,
                         "alternatives": {"type": "array", "items": S}, "risk_level": I(1, 5), "risk_assessment": S,
                         "expected_implementation_time": S, "rejection_consequences": S,
                         "block_current_task": {"type": "boolean"}, "opportunity_id": NS}),
                 request_approval, agent_kinds=both),
        ToolSpec("propose_shared_knowledge",
                 "Propose general, public knowledge for all agents (never customer data or private plans). Manager reviews it.",
                 schema({"category": {"type": "string", "enum": ["public_research", "tool", "how_to", "platform_policy", "general"]},
                         "title": S, "content": S, "source_urls": {"type": "array", "items": S}}), propose_shared_knowledge),
        ToolSpec("sandbox_exec", "Run a command inside your isolated workspace container (no secrets, restricted network).",
                 schema({"command": {"type": "array", "items": S, "minItems": 1},
                         "timeout_s": I(1, 600)}), sandbox_exec, risk_level=2, rate_limit_per_hour=200),
    ]
