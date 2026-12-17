from decimal import Decimal

import pytest

from apc.config import load_config
from apc.llm.fake import FakeProvider, text_reply
from apc.llm.router import BudgetBlocked, ModelRouter, RouteNotAllowed
from apc.llm.types import LLMResponse, ProviderError, Usage
from helpers import scalar


def test_config_is_consistent_and_prices_tokens():
    cfg = load_config()
    assert cfg.route("worker").chain[0] == "claude-sonnet-5-5"
    assert cfg.route_for_task("build").name == "coding"
    assert cfg.route_for_task("unknown-type").name == "worker"
    opus = cfg.pricing("claude-opus-5-5")
    assert opus.cost(1_000_000, 0) == Decimal("4.000000")
    assert opus.cost(0, 1_000_000) == Decimal("20.000000")
    assert opus.cost(0, 0, cache_read=1_000_000) == Decimal("0.200000")
    assert opus.cost(0, 0, cache_write=1_000_000) == Decimal("5.000000")
    assert cfg.pricing("claude-haiku-5-5").server_side_fallback is False
    assert cfg.pricing("claude-sonnet-5-5").server_side_fallback is True


def test_successful_call_is_recorded_with_cost(database, seeded):
    fake = FakeProvider([text_reply("ok", tokens=(1_000_000, 100_000))])
    router = ModelRouter(load_config(), database, {"anthropic": fake})
    resp = router.call(agent_id=seeded.agents["A"], route="worker", system="s", messages=[{"role": "user", "content": "hi"}])
    assert resp.text() == "ok"
    req = fake.requests[0]
    assert (req.model, req.effort, req.max_tokens, req.server_side_fallback) == ("claude-sonnet-5-5", "medium", 16000, True)
    # 1M input * $2 + 100k output * $10/M = 3.00
    assert scalar(database, "select cost_usd from model_usage where outcome='success'") == Decimal("3.000000")


def test_retryable_error_falls_back_to_next_model(database, seeded):
    fake = FakeProvider([ProviderError("overloaded", retryable=True, code="529"), text_reply("from fallback")])
    router = ModelRouter(load_config(), database, {"anthropic": fake})
    resp = router.call(agent_id=seeded.agents["A"], route="fast", system="s", messages=[{"role": "user", "content": "x"}])
    assert [r.model for r in fake.requests] == ["claude-haiku-5-5", "claude-sonnet-5-5"]
    assert resp.text() == "from fallback"
    assert scalar(database, "select string_agg(outcome, ',' order by created_at) from model_usage") == "error,fallback"


def test_non_retryable_error_is_raised(database, seeded):
    fake = FakeProvider([ProviderError("bad", retryable=False, code="bad_request")])
    router = ModelRouter(load_config(), database, {"anthropic": fake})
    with pytest.raises(ProviderError):
        router.call(agent_id=seeded.agents["A"], route="worker", system="s", messages=[{"role": "user", "content": "x"}])
    assert len(fake.requests) == 1


def test_daily_cap_blocks_calls(database, seeded):
    with database.admin() as c:
        c.execute("insert into model_usage(agent_id,route,provider,model_id,cost_usd,outcome) "
                  "values (%s,'worker','anthropic','claude-sonnet-5-5',1.50,'success')", (seeded.agents["A"],))
    fake = FakeProvider([text_reply("never")])
    router = ModelRouter(load_config(), database, {"anthropic": fake})
    with pytest.raises(BudgetBlocked):
        router.call(agent_id=seeded.agents["A"], route="worker", system="s", messages=[{"role": "user", "content": "x"}])
    assert fake.requests == []
    assert scalar(database, "select count(*) from model_usage where outcome='budget_blocked'") == 1
    # other agents are unaffected
    fake.steps.append(text_reply("fine"))
    router.call(agent_id=seeded.agents["B"], route="worker", system="s", messages=[{"role": "user", "content": "x"}])


def test_escalation_route_needs_approval(database, seeded):
    router = ModelRouter(load_config(), database, {"anthropic": FakeProvider()})
    with pytest.raises(RouteNotAllowed):
        router.call(agent_id=seeded.agents["A"], route="escalation", system="s", messages=[])


def test_server_side_fallback_served_by_other_model_is_marked(database, seeded):
    resp = LLMResponse(model="claude-opus-4-8", stop_reason="end_turn", content=[{"type": "text", "text": "x"}],
                       usage=Usage(10, 10))
    router = ModelRouter(load_config(), database, {"anthropic": FakeProvider([resp])})
    router.call(agent_id=seeded.agents["A"], route="worker", system="s", messages=[{"role": "user", "content": "x"}])
    assert scalar(database, "select outcome || ':' || model_id from model_usage") == "fallback:claude-opus-4-8"


def _set_trial(database, seeded, **trial):
    import json
    with database.admin() as c:
        c.execute("update challenges set settings = settings || jsonb_build_object('trial', %s::jsonb) "
                  "where id = (select challenge_id from agents where id = %s)", (json.dumps(trial), seeded.agents["A"]))


def test_trial_caps_per_agent_and_total(database, seeded):
    _set_trial(database, seeded, start="2000-01-01T00:00:00Z", end="2999-01-01T00:00:00Z", per_agent_usd=2, total_usd=3)
    with database.admin() as c:
        c.execute("update budgets set daily_model_cap_usd = 10")
        c.execute("insert into model_usage(agent_id,route,provider,model_id,cost_usd,outcome) "
                  "values (%s,'worker','anthropic','claude-sonnet-5-5',2.00,'success')", (seeded.agents["A"],))
    fake = FakeProvider([text_reply("ok")])
    router = ModelRouter(load_config(), database, {"anthropic": fake})
    with pytest.raises(BudgetBlocked, match="agent spent"):
        router.call(agent_id=seeded.agents["A"], route="worker", system="s", messages=[{"role": "user", "content": "x"}])
    router.call(agent_id=seeded.agents["B"], route="worker", system="s", messages=[{"role": "user", "content": "x"}])
    with database.admin() as c:
        c.execute("insert into model_usage(agent_id,route,provider,model_id,cost_usd,outcome) "
                  "values (%s,'worker','anthropic','claude-sonnet-5-5',1.00,'success')", (seeded.agents["C"],))
    with pytest.raises(BudgetBlocked, match="all agents spent"):
        router.call(agent_id=seeded.agents["B"], route="worker", system="s", messages=[{"role": "user", "content": "x"}])


def test_trial_window_end_blocks_calls(database, seeded):
    _set_trial(database, seeded, start="2000-01-01T00:00:00Z", end="2001-01-01T00:00:00Z", per_agent_usd=2, total_usd=6)
    fake = FakeProvider([text_reply("never")])
    router = ModelRouter(load_config(), database, {"anthropic": fake})
    with pytest.raises(BudgetBlocked, match="ended"):
        router.call(agent_id=seeded.agents["A"], route="worker", system="s", messages=[{"role": "user", "content": "x"}])
    assert fake.requests == []


def test_max_tokens_shrinks_so_one_call_cannot_overshoot_the_cap(database, seeded):
    with database.admin() as c:   # daily cap 1.50, 1.45 already spent -> 0.05 headroom
        c.execute("insert into model_usage(agent_id,route,provider,model_id,cost_usd,outcome) "
                  "values (%s,'worker','anthropic','claude-sonnet-5-5',1.45,'success')", (seeded.agents["A"],))
    fake = FakeProvider([text_reply("ok")])
    router = ModelRouter(load_config(), database, {"anthropic": fake})
    router.call(agent_id=seeded.agents["A"], route="worker", system="s", messages=[{"role": "user", "content": "x"}])
    sent = fake.requests[0].max_tokens
    assert 1024 <= sent < 16000 and sent * 10 / 1_000_000 <= 0.05


def test_too_little_headroom_blocks_before_calling(database, seeded):
    with database.admin() as c:
        c.execute("insert into model_usage(agent_id,route,provider,model_id,cost_usd,outcome) "
                  "values (%s,'worker','anthropic','claude-sonnet-5-5',1.495,'success')", (seeded.agents["A"],))
    fake = FakeProvider([text_reply("never")])
    router = ModelRouter(load_config(), database, {"anthropic": fake})
    with pytest.raises(BudgetBlocked, match="not enough"):
        router.call(agent_id=seeded.agents["A"], route="worker", system="s", messages=[{"role": "user", "content": "x"}])
    assert fake.requests == []
