"""Scripted provider for tests: no network, no credits spent."""
from __future__ import annotations

import copy
from collections import deque
from typing import Callable, Iterable

from apc.llm.types import LLMRequest, LLMResponse, ProviderError, Usage

Step = LLMResponse | ProviderError | Callable[[LLMRequest], LLMResponse]


class FakeProvider:
    name = "fake"

    def __init__(self, steps: Iterable[Step] = ()):
        self.steps: deque[Step] = deque(steps)
        self.requests: list[LLMRequest] = []

    def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(copy.deepcopy(request))   # snapshot: the runner keeps mutating its history
        if not self.steps:
            raise AssertionError("FakeProvider ran out of scripted steps")
        step = self.steps.popleft()
        if isinstance(step, ProviderError):
            raise step
        if callable(step) and not isinstance(step, LLMResponse):
            return step(request)
        if step.model == "":
            step.model = request.model
        return step


def text_reply(text: str, *, model: str = "", tokens=(100, 20)) -> LLMResponse:
    return LLMResponse(model=model, stop_reason="end_turn", content=[{"type": "text", "text": text}],
                       usage=Usage(input_tokens=tokens[0], output_tokens=tokens[1]))


def tool_call(name: str, args: dict, *, call_id: str = "toolu_1", model: str = "", tokens=(100, 20)) -> LLMResponse:
    return LLMResponse(model=model, stop_reason="tool_use",
                       content=[{"type": "tool_use", "id": call_id, "name": name, "input": args}],
                       usage=Usage(input_tokens=tokens[0], output_tokens=tokens[1]))
