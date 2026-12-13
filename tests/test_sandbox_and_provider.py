from contextlib import contextmanager

from anthropic.types.beta import BetaMessage

from apc.llm.anthropic_provider import FALLBACK_BETA, AnthropicProvider
from apc.llm.types import LLMRequest
from apc.sandbox.docker import SandboxSpec, docker_run_args, proxy_config


def test_sandbox_run_args_enforce_isolation():
    args = docker_run_args(SandboxSpec("A"))
    joined = " ".join(args)
    for flag in ["--read-only", "--cap-drop ALL", "no-new-privileges:true", "--pids-limit 128", "--memory 512m",
                 "--cpus 0.5", "--user 10001:10001", "--network apc-net-a", "HTTPS_PROXY=http://apc-proxy-a:3128"]:
        assert flag in joined, flag
    assert "docker.sock" not in joined and "--privileged" not in joined


def test_proxy_allowlist():
    conf = proxy_config(SandboxSpec("B", allowed_domains=("Polar.sh", "api.github.com")))
    assert "dstdomain .api.github.com .polar.sh" in conf
    assert conf.index("http_access deny private_dst") < conf.index("http_access allow allowed_sites")
    assert "http_access deny all" in conf
    assert ".none.invalid" in proxy_config(SandboxSpec("C"))


class _Stream:
    def __init__(self, msg):
        self.msg = msg

    def get_final_message(self):
        return self.msg


class _FakeClient:
    def __init__(self, msg):
        self.calls = []
        outer = self

        class Messages:
            @contextmanager
            def stream(self, **kw):
                outer.calls.append(kw)
                yield _Stream(msg)

        class Beta:
            messages = Messages()

        self.beta = Beta()


def test_anthropic_provider_builds_request_and_normalises_response():
    msg = BetaMessage.model_validate({
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-sonnet-5-5",
        "content": [{"type": "text", "text": "hello"},
                    {"type": "tool_use", "id": "toolu_9", "name": "recall", "input": {"query": None, "limit": 1}}],
        "stop_reason": "tool_use", "stop_sequence": None,
        "usage": {"input_tokens": 12, "output_tokens": 7, "cache_read_input_tokens": 3, "cache_creation_input_tokens": 0},
    })
    client = _FakeClient(msg)
    p = AnthropicProvider(client)  # type: ignore[arg-type]
    tool = {"name": "recall", "description": "d", "input_schema": {"type": "object", "properties": {}, "required": [],
                                                                     "additionalProperties": False}}
    resp = p.complete(LLMRequest(model="claude-sonnet-5-5", system="sys", messages=[{"role": "user", "content": "hi"}],
                                 max_tokens=1000, effort="medium", tools=[tool],
                                 server_tools=[{"type": "web_search_20260318", "name": "web_search"}],
                                 server_side_fallback=True))
    kw = client.calls[0]
    assert kw["betas"] == [FALLBACK_BETA] and kw["fallbacks"] == "default"
    assert kw["output_config"] == {"effort": "medium"} and "thinking" not in kw and "tool_choice" not in kw
    assert kw["tools"][0]["strict"] is True and kw["tools"][1]["type"] == "web_search_20260318"
    assert kw["cache_control"] == {"type": "ephemeral"}
    assert resp.stop_reason == "tool_use" and resp.tool_uses()[0]["id"] == "toolu_9"
    assert (resp.usage.input_tokens, resp.usage.cache_read_tokens) == (12, 3)
