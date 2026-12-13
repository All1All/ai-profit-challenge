"""Live Claude API smoke tests. Skipped unless APC_LIVE_TESTS=1 and ANTHROPIC_API_KEY are set.

They spend real money (a few cents per run), so CI runs them only on manual dispatch and on pushes
to main (.github/workflows/live.yml), never on every pull request. Keep prompts and max_tokens tiny.
"""
import os

import pytest

from apc.config import load_config
from apc.llm.anthropic_provider import AnthropicProvider
from apc.llm.router import ModelRouter
from helpers import add_task, scalar

pytestmark = pytest.mark.skipif(
    os.environ.get("APC_LIVE_TESTS") != "1" or not os.environ.get("ANTHROPIC_API_KEY"),
    reason="live API tests need APC_LIVE_TESTS=1 and ANTHROPIC_API_KEY")


def router(db):
    return ModelRouter(load_config(), db, {"anthropic": AnthropicProvider()})


@pytest.mark.parametrize("route", ["fast", "worker"])
def test_route_text_reply_is_metered(database, seeded, route):
    agent = seeded.agents["A"]
    task = add_task(database, seeded, "A", title=f"live-{route}")
    resp = router(database).call(agent_id=agent, route=route, system="Reply with exactly one word.",
                                 messages=[{"role": "user", "content": "Say OK."}], task_id=task)
    assert resp.stop_reason == "end_turn" and "ok" in resp.text().lower()
    assert resp.usage.input_tokens > 0 and resp.usage.output_tokens > 0
    assert scalar(database, "select count(*) from model_usage where agent_id=%s and outcome='success' and cost_usd > 0",
                  agent) == 1


def test_strict_tool_call_round_trip(database, seeded):
    tool = {"name": "remember", "description": "Save a note.", "strict": True,
            "input_schema": {"type": "object", "properties": {"content": {"type": "string"}},
                             "required": ["content"], "additionalProperties": False}}
    r = router(database)
    msgs = [{"role": "user", "content": "Use the remember tool once to save the note 'hello'. Then say done."}]
    resp = r.call(agent_id=seeded.agents["A"], route="fast", system="You are a test agent.", messages=msgs, tools=[tool])
    uses = resp.tool_uses()
    assert resp.stop_reason == "tool_use" and uses and uses[0]["input"]["content"].lower() == "hello"
    msgs += [{"role": "assistant", "content": resp.content},
             {"role": "user", "content": [{"type": "tool_result", "tool_use_id": uses[0]["id"], "content": "saved"}]}]
    final = r.call(agent_id=seeded.agents["A"], route="fast", system="You are a test agent.", messages=msgs, tools=[tool])
    assert final.stop_reason == "end_turn"
