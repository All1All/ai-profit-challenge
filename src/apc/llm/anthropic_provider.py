"""Anthropic Claude provider (official `anthropic` Python SDK).

API facts applied here (Claude API reference, cached 2026-11-03):
* Opus 5.5 / Sonnet 5.5 / Haiku 5.5 run adaptive thinking by default; `thinking` is omitted and
  depth is set with `output_config.effort` (Opus 5.5 defaults to `medium`, so it is always sent).
* Forced tool_choice (any/tool) is rejected on these models: we use the default `auto` and
  `strict: true` tool schemas.
* Server-side refusal fallback: beta `server-side-fallback-2026-07-01` with `fallbacks: "default"`.
* Streaming + `get_final_message()` avoids HTTP timeouts on large `max_tokens`.
* Top-level `cache_control` enables automatic prompt caching of the stable prefix.
"""
from __future__ import annotations

import anthropic

from apc.llm.strict_schema import prepare_tools
from apc.llm.types import LLMRequest, LLMResponse, ProviderError, Usage

FALLBACK_BETA = "server-side-fallback-2026-07-01"


class AnthropicProvider:
    name = "anthropic"

    def __init__(self, client: anthropic.Anthropic | None = None):
        # Zero-arg client resolves ANTHROPIC_API_KEY / auth profile from the environment.
        self.client = client or anthropic.Anthropic()

    def complete(self, request: LLMRequest) -> LLMResponse:
        params: dict = {
            "model": request.model,
            "max_tokens": request.max_tokens,
            "system": request.system,
            "messages": request.messages,
            "output_config": {"effort": request.effort},
            "cache_control": {"type": "ephemeral"},
        }
        tools = prepare_tools(list(request.tools)) + list(request.server_tools)
        if tools:
            params["tools"] = tools
        betas: list[str] = []
        if request.server_side_fallback:
            betas.append(FALLBACK_BETA)
            params["fallbacks"] = "default"
        try:
            with self.client.beta.messages.stream(betas=betas, **params) as stream:
                msg = stream.get_final_message()
        except anthropic.BadRequestError as e:
            raise ProviderError(f"bad request: {e.message}", retryable=False, code="bad_request") from e
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as e:
            raise ProviderError(f"auth: {e.message}", retryable=False, code="auth") from e
        except anthropic.NotFoundError as e:
            raise ProviderError(f"model not found: {e.message}", retryable=True, code="not_found") from e
        except anthropic.RateLimitError as e:
            raise ProviderError("rate limited after SDK retries", retryable=True, code="rate_limited") from e
        except anthropic.APIStatusError as e:
            raise ProviderError(f"api error {e.status_code}", retryable=e.status_code >= 500, code=str(e.status_code)) from e
        except anthropic.APIConnectionError as e:
            raise ProviderError("connection error", retryable=True, code="connection") from e

        u = msg.usage
        stop_details = getattr(msg, "stop_details", None)
        container = getattr(msg, "container", None)
        return LLMResponse(
            model=msg.model,
            stop_reason=msg.stop_reason or "end_turn",
            content=[b.to_dict() for b in msg.content],
            usage=Usage(
                input_tokens=u.input_tokens or 0,
                output_tokens=u.output_tokens or 0,
                cache_read_tokens=getattr(u, "cache_read_input_tokens", 0) or 0,
                cache_write_tokens=getattr(u, "cache_creation_input_tokens", 0) or 0,
            ),
            request_id=getattr(msg, "_request_id", None),
            refusal_category=getattr(stop_details, "category", None) if msg.stop_reason == "refusal" and stop_details else None,
            container_id=getattr(container, "id", None) if container else None,
        )
