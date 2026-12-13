"""Experiment management: hypothesis -> metric -> capped budget -> result -> lesson.

The database freezes a running experiment's hypothesis, metric, target and cap, makes closed
experiments final, requires learnings on close, and blocks spend above the cap.
"""
from __future__ import annotations

from decimal import Decimal

from apc.tools.base import ToolContext, ToolResult, ToolSpec, schema
from apc.tools.builtin import NS, S, I, _json, _one, _rows

MAX_RUNNING = 3
NUM_OR_NULL = {"type": ["number", "null"]}


def start_experiment(ctx: ToolContext, a: dict) -> ToolResult:
    running = _one(ctx, "select count(*) as n from experiments where agent_id=%s and status='running'", (str(ctx.agent_id),))["n"]
    if running >= MAX_RUNNING:
        return ToolResult(f"You already run {running} experiments (max {MAX_RUNNING}). Close one first.", is_error=True)
    cap = Decimal(str(a["budget_cap_usd"]))
    if cap > 0:
        b = _one(ctx, "select budget_available(id) as v from budgets where agent_id=%s", (str(ctx.agent_id),))
        avail = b["v"] if b else Decimal(0)
        if cap > avail:
            return ToolResult(f"Budget cap {cap} exceeds your available budget {avail}.", is_error=True)
    row = _one(ctx, "insert into experiments(agent_id,workspace_id,project_id,hypothesis,success_metric,target_value,"
                    "budget_cap_usd,status,started_at) values (%s,%s,%s,%s,%s,%s,%s,'running',now()) returning id",
               (str(ctx.agent_id), str(ctx.workspace_id), a["project_id"], a["hypothesis"], a["success_metric"],
                a["target_value"], cap))
    return ToolResult(_json({"experiment_id": row["id"], "status": "running"}))


def close_experiment(ctx: ToolContext, a: dict) -> ToolResult:
    row = _one(ctx, "update experiments set status=%s, observed_value=%s, learnings=%s, ended_at=now() "
                    "where id=%s and agent_id=%s and status='running' returning id, hypothesis",
               (a["outcome"], a["observed_value"], a["learnings"], a["experiment_id"], str(ctx.agent_id)))
    if row is None:
        return ToolResult("Experiment not found or not running.", is_error=True)
    spent = _one(ctx, "select experiment_spend(%s) as v", (a["experiment_id"],))["v"]
    _rows(ctx, "insert into agent_memory(agent_id,workspace_id,memory_type,key,content,importance) "
               "values (%s,%s,'reflection',%s,%s,4) on conflict (agent_id,key) where key is not null "
               "do update set content=excluded.content returning id",
          (str(ctx.agent_id), str(ctx.workspace_id), f"experiment:{row['id']}",
           f"Experiment {a['outcome']}: '{row['hypothesis']}' (spent {spent} USD). Lesson: {a['learnings']}"))
    return ToolResult(_json({"experiment_id": row["id"], "status": a["outcome"], "spent_usd": spent}))


def list_experiments(ctx: ToolContext, a: dict) -> ToolResult:
    rows = _rows(ctx, "select id, project_id, hypothesis, success_metric, target_value, observed_value, budget_cap_usd, "
                      "experiment_spend(id) as spent_usd, status, learnings, started_at, ended_at from experiments "
                      "where agent_id=%s and (%s::text is null or status=%s) order by created_at desc limit %s",
                 (str(ctx.agent_id), a["status"], a["status"], a["limit"]))
    return ToolResult(_json(rows))


def experiment_tools() -> list[ToolSpec]:
    status = {"type": ["string", "null"], "enum": ["planned", "running", "succeeded", "failed", "stopped", None]}
    return [
        ToolSpec("start_experiment",
                 "Start a small, measurable experiment: a falsifiable hypothesis, one success metric, a target and a "
                 "budget cap (0 if free). The cap cannot be raised later.",
                 schema({"project_id": NS, "hypothesis": S, "success_metric": S, "target_value": NUM_OR_NULL,
                         "budget_cap_usd": {"type": "number", "minimum": 0, "maximum": 100}}), start_experiment),
        ToolSpec("close_experiment", "Close a running experiment with the observed result and the lesson learned.",
                 schema({"experiment_id": S, "outcome": {"type": "string", "enum": ["succeeded", "failed", "stopped"]},
                         "observed_value": NUM_OR_NULL, "learnings": {"type": "string", "minLength": 10}}), close_experiment),
        ToolSpec("list_experiments", "List your experiments with spend against cap.",
                 schema({"status": status, "limit": I(1, 50)}), list_experiments),
    ]
