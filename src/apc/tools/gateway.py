"""Tool gateway: the single choke point for every agent tool call.

Order of checks: known tool -> input schema -> ABAC permission (DB) -> rate limit ->
budget reservation (paid tools) -> execute -> settle cost -> audit event.
Denials are returned to the model as tool errors so the agent can adapt (e.g. request approval).
"""
from __future__ import annotations

import json
import logging
import time
from collections import defaultdict, deque
from decimal import Decimal
from typing import Any

import jsonschema

from apc.tools.base import ToolContext, ToolResult, ToolSpec

log = logging.getLogger(__name__)
SECRET_HINTS = ("token", "key", "password", "secret", "authorization", "cookie")


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: ("[REDACTED]" if any(h in k.lower() for h in SECRET_HINTS) else redact(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    if isinstance(value, str) and len(value) > 500:
        return value[:500] + "…"
    return value


class ToolRegistry:
    def __init__(self, specs: list[ToolSpec]):
        names = [s.name for s in specs]
        if len(names) != len(set(names)):
            raise ValueError("duplicate tool names")
        for s in specs:
            jsonschema.Draft202012Validator.check_schema(s.input_schema)
        self.specs = {s.name: s for s in specs}

    def get(self, name: str) -> ToolSpec | None:
        return self.specs.get(name)

    def for_agent_kind(self, kind: str) -> list[ToolSpec]:
        return [s for s in self.specs.values() if kind in s.agent_kinds]


class ToolGateway:
    def __init__(self, registry: ToolRegistry, *, clock=time.monotonic):
        self.registry = registry
        self.clock = clock
        self._calls: dict[tuple[str, str], deque[float]] = defaultdict(deque)

    def _event(self, ctx: ToolContext, event: str, data: dict[str, Any]) -> None:
        with ctx.db.session(ctx.principal_id) as c:
            c.execute("select log_event(%s, %s, %s::jsonb)", (event, str(ctx.agent_id), json.dumps(redact(data), default=str)))

    def _rate_ok(self, ctx: ToolContext, spec: ToolSpec) -> bool:
        q = self._calls[(str(ctx.agent_id), spec.name)]
        now = self.clock()
        while q and now - q[0] > 3600:
            q.popleft()
        if len(q) >= spec.rate_limit_per_hour:
            return False
        q.append(now)
        return True

    def tools_for(self, ctx: ToolContext, agent_kind: str) -> list[ToolSpec]:
        """Tools to advertise to the model: only those the agent currently holds a permission for."""
        out = []
        with ctx.db.session(ctx.principal_id) as c:
            for s in self.registry.for_agent_kind(agent_kind):
                ok = c.execute("select agent_has_permission(%s,%s,%s,%s::smallint,%s) as ok",
                               (str(ctx.agent_id), s.permission_code, s.resource_type, s.risk_level,
                                str(ctx.project_id) if ctx.project_id else None)).fetchone()["ok"]
                if ok:
                    out.append(s)
        return out

    def execute(self, ctx: ToolContext, name: str, args: dict[str, Any]) -> ToolResult:
        spec = self.registry.get(name)
        if spec is None:
            return ToolResult(f"Unknown tool {name!r}.", is_error=True)
        try:
            jsonschema.validate(args, spec.input_schema)
        except jsonschema.ValidationError as e:
            return ToolResult(f"Invalid input for {name}: {e.message}", is_error=True)

        with ctx.db.session(ctx.principal_id) as c:
            allowed = c.execute("select agent_has_permission(%s,%s,%s,%s::smallint,%s) as ok",
                                (str(ctx.agent_id), spec.permission_code, spec.resource_type, spec.risk_level,
                                 str(ctx.project_id) if ctx.project_id else None)).fetchone()["ok"]
        if not allowed:
            self._event(ctx, "tool_denied", {"tool": name, "reason": "permission"})
            return ToolResult(
                f"Permission denied for {name} ({spec.permission_code}, risk {spec.risk_level}). "
                "Use request_approval with a full justification if this is needed; continue other work meanwhile.",
                is_error=True)
        if not self._rate_ok(ctx, spec):
            self._event(ctx, "tool_denied", {"tool": name, "reason": "rate_limit"})
            return ToolResult(f"Rate limit reached for {name} ({spec.rate_limit_per_hour}/hour). Try later.", is_error=True)

        reservation = None
        if spec.cost_usd is not None:
            est = Decimal(spec.cost_usd(args))
            if est > 0:
                try:
                    with ctx.db.session(ctx.principal_id) as c:
                        reservation = c.execute("select reserve_budget(%s,%s,%s) as r",
                                                (str(ctx.agent_id), est, f"tool:{name}")).fetchone()["r"]
                except Exception as e:  # insufficient budget, challenge not running, ...
                    self._event(ctx, "tool_denied", {"tool": name, "reason": "budget", "detail": str(e)})
                    return ToolResult(f"Budget check failed for {name}: {getattr(e, 'diag', None) and e.diag.message_primary or e}",
                                      is_error=True)
        try:
            result = spec.handler(ctx, args)
        except Exception as e:  # noqa: BLE001 - surface tool failures to the model, never crash the loop
            log.exception("tool %s failed", name)
            result = ToolResult(f"Tool {name} failed: {type(e).__name__}: {e}", is_error=True)

        if reservation is not None:
            with ctx.db.session(ctx.principal_id) as c:
                cost = result.actual_cost_usd
                if result.is_error or not cost:
                    c.execute("select release_reservation(%s)", (reservation,))
                else:
                    c.execute("select consume_reservation(%s,%s,%s,%s,%s)",
                              (reservation, cost, spec.expense_category, spec.vendor, f"tool:{name}"))
        self._event(ctx, "tool_executed", {"tool": name, "args": args, "is_error": result.is_error,
                                           "task_state": result.task_state})
        return result
