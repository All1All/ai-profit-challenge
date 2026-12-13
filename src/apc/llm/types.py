"""Provider-neutral request/response types for the model router."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class LLMRequest:
    model: str
    system: str
    messages: list[dict[str, Any]]
    max_tokens: int
    effort: str = "medium"
    tools: list[dict[str, Any]] = field(default_factory=list)          # client tools (JSON schema)
    server_tools: list[dict[str, Any]] = field(default_factory=list)   # provider-hosted tools (e.g. web search)
    server_side_fallback: bool = False


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


@dataclass
class LLMResponse:
    model: str                       # model that actually served the request
    stop_reason: str                 # end_turn | tool_use | pause_turn | max_tokens | refusal | ...
    content: list[dict[str, Any]]    # raw blocks; append unchanged to history (thinking blocks must be preserved)
    usage: Usage
    request_id: str | None = None
    refusal_category: str | None = None
    container_id: str | None = None

    def text(self) -> str:
        return "".join(b.get("text", "") for b in self.content if b.get("type") == "text")

    def tool_uses(self) -> list[dict[str, Any]]:
        return [b for b in self.content if b.get("type") == "tool_use"]


class ProviderError(Exception):
    """A failed provider call. `retryable` errors move the router to the next model in the chain."""

    def __init__(self, message: str, *, retryable: bool, code: str | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.code = code


class LLMProvider(Protocol):
    name: str

    def complete(self, request: LLMRequest) -> LLMResponse: ...
