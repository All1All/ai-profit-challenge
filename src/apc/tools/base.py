"""Tool contracts shared by the gateway, the registry and the agent runner."""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable, Protocol
from uuid import UUID


class Sandbox(Protocol):
    def exec(self, command: list[str], *, timeout_s: int) -> dict[str, Any]: ...


@dataclass
class ToolContext:
    agent_id: UUID
    principal_id: UUID
    workspace_id: UUID
    challenge_id: UUID
    db: Any                      # apc.db.Database
    task_id: UUID | None = None
    project_id: UUID | None = None
    sandbox: Sandbox | None = None


@dataclass
class ToolResult:
    content: str
    is_error: bool = False
    task_state: str | None = None          # e.g. 'waiting_approval' pauses the current task
    approval_request_id: UUID | None = None
    actual_cost_usd: Decimal | None = None


Handler = Callable[[ToolContext, dict[str, Any]], ToolResult]


@dataclass
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Handler
    risk_level: int = 1
    resource_type: str = "tool"
    agent_kinds: tuple[str, ...] = ("competitor",)
    rate_limit_per_hour: int = 120
    cost_usd: Callable[[dict[str, Any]], Decimal] | None = None   # paid tools reserve budget first
    expense_category: str = "tooling"
    vendor: str = "platform"
    permission: str | None = None

    @property
    def permission_code(self) -> str:
        return self.permission or f"tool:{self.name}"

    def api_definition(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description, "input_schema": self.input_schema}


def schema(properties: dict[str, Any]) -> dict[str, Any]:
    """Strict-mode friendly object schema: every property required, no extras.
    Optional values are expressed as a union with null."""
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}
