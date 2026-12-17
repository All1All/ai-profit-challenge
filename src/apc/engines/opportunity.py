"""Business discovery engine: rank, select and reject opportunities.

Scores and the weighted total live in the database (opportunities.total_score). Selection rules
(at least two research records, a realistic 30-day customer estimate) are enforced by a trigger,
so these tools cannot bypass them.
"""
from __future__ import annotations

from apc.engines.market_guard import REFUSAL, off_market
from apc.tools.base import ToolContext, ToolResult, ToolSpec, schema
from apc.tools.builtin import I, S, _json, _one, _rows

STATUSES = ["identified", "researching", "validated", "selected", "active", "rejected", "abandoned"]
OPEN_STATUSES = ("identified", "researching", "validated")


def list_opportunities(ctx: ToolContext, a: dict) -> ToolResult:
    rows = _rows(ctx, "select id, title, market, business_model, status, total_score, evidence_count, "
                      "realistic_customers_30d, rejection_reason from opportunities "
                      "where agent_id=%s and (%s::text is null or status=%s) "
                      "order by total_score desc, created_at limit %s",
                 (str(ctx.agent_id), a["status"], a["status"], a["limit"]))
    return ToolResult(_json(rows))


def select_opportunity(ctx: ToolContext, a: dict) -> ToolResult:
    opp = _one(ctx, "select title, description, business_model from opportunities where id=%s and agent_id=%s",
               (a["opportunity_id"], str(ctx.agent_id)))
    if opp and off_market(opp["title"], opp["description"], opp["business_model"]):
        return ToolResult(REFUSAL, is_error=True)
    row = _one(ctx, "update opportunities set status='selected' where id=%s and agent_id=%s and status = any(%s) "
                    "returning id, title, total_score",
               (a["opportunity_id"], str(ctx.agent_id), list(OPEN_STATUSES)))
    if row is None:
        return ToolResult("Opportunity not found or not open for selection.", is_error=True)
    _rows(ctx, "insert into agent_memory(agent_id,workspace_id,memory_type,key,content,importance) "
               "values (%s,%s,'semantic',%s,%s,4) on conflict (agent_id,key) where key is not null "
               "do update set content=excluded.content returning id",
          (str(ctx.agent_id), str(ctx.workspace_id), f"decision:opportunity:{row['id']}",
           f"Selected opportunity '{row['title']}' (score {row['total_score']}): {a['reason']}"))
    return ToolResult(_json({**row, "status": "selected",
                             "next": "Create a project for it and plan the fastest path to a first verified sale."}))


def reject_opportunity(ctx: ToolContext, a: dict) -> ToolResult:
    row = _one(ctx, "update opportunities set status='rejected', rejection_reason=%s where id=%s and agent_id=%s "
                    "and status not in ('rejected','abandoned') returning id, title",
               (a["reason"], a["opportunity_id"], str(ctx.agent_id)))
    if row is None:
        return ToolResult("Opportunity not found or already closed.", is_error=True)
    return ToolResult(_json({**row, "status": "rejected"}))


def opportunity_tools() -> list[ToolSpec]:
    return [
        ToolSpec("list_opportunities", "List your opportunities ranked by weighted score (0-100). status may be null for all.",
                 schema({"status": {"type": ["string", "null"], "enum": STATUSES + [None]}, "limit": I(1, 50)}),
                 list_opportunities),
        ToolSpec("select_opportunity",
                 "Select an opportunity to pursue. Requires at least 2 linked research records and a realistic "
                 "30-day customer estimate; explain why it beats the alternatives.",
                 schema({"opportunity_id": S, "reason": S}), select_opportunity),
        ToolSpec("reject_opportunity", "Reject an opportunity with the evidence-based reason.",
                 schema({"opportunity_id": S, "reason": S}), reject_opportunity),
    ]
