"""Decision D-016: model costs are paid from each competitor's own USD 100 budget."""
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import psycopg
import pytest

from apc.engines.scheduler import Scheduler
from apc.llm.fake import text_reply
from helpers import add_task, make_runtime, scalar


def available(db, agent):
    with db.session(db.system_principal()) as c:
        return c.execute("select budget_available(id) as v from budgets where agent_id=%s", (agent,)).fetchone()["v"]


def usage(db, agent, cost, when=None):
    with db.admin() as c:
        c.execute("insert into model_usage(agent_id,route,provider,model_id,cost_usd,outcome,created_at) "
                  "values (%s,'worker','anthropic','m',%s,'success',%s)", (agent, cost, when or datetime.now(timezone.utc)))


def as_system(db, seeded, sql, *args):
    with db.session(seeded.system_principal) as c:
        return c.execute(sql, args).fetchone()


def test_unposted_usage_reduces_budget_immediately(database, seeded):
    a = seeded.agents["A"]
    usage(database, a, Decimal("2.504"))
    assert available(database, a) == Decimal("97.50")


def test_daily_posting_moves_cost_to_budget_and_ledger_once(database, seeded):
    a = seeded.agents["B"]
    yesterday = datetime.now(timezone.utc) - timedelta(days=1)
    usage(database, a, Decimal("1.20"), yesterday)
    usage(database, a, Decimal("0.30"))
    assert available(database, a) == Decimal("98.50")
    for _ in range(2):
        as_system(database, seeded, "select post_model_usage_to_ledger(%s,%s)", a, yesterday.date())
    assert available(database, a) == Decimal("98.50")       # no double count
    assert scalar(database, "select sum(amount_usd) from budget_transactions where agent_id=%s and tx_type='model_usage'", a) == Decimal("-1.20")
    assert scalar(database, "select sum(amount_usd) from profit_ledger where agent_id=%s and entry_type='model_usage'", a) == Decimal("-1.20")
    with pytest.raises(psycopg.errors.CheckViolation):
        as_system(database, seeded, "select post_model_usage_to_ledger(%s,%s)", a, datetime.now(timezone.utc).date())


def test_scheduler_posts_yesterday(database, seeded):
    a = seeded.agents["C"]
    usage(database, a, Decimal("0.75"), datetime.now(timezone.utc) - timedelta(days=1))
    out = Scheduler(database).run(seeded.challenge_id)
    assert out.maintenance["model_usage_posted"]["C"] == Decimal("0.75")
    assert available(database, a) == Decimal("99.25")


def test_model_spend_can_overdraw_but_then_blocks_the_agent(database, seeded):
    a = seeded.agents["A"]
    usage(database, a, Decimal("100.40"), datetime.now(timezone.utc) - timedelta(days=1))
    as_system(database, seeded, "select post_model_usage_to_ledger(%s,%s)", a, (datetime.now(timezone.utc) - timedelta(days=1)).date())
    assert available(database, a) == Decimal("-0.40")
    fake, _, _, runner = make_runtime(database, [text_reply("never called")])
    tid = add_task(database, seeded, "A")
    out = runner.run_next(a)
    assert out.status == "blocked" and "budget exhausted" in out.summary
    assert fake.requests == []
    assert scalar(database, "select blocked_reason from tasks where id=%s", tid) == "budget exhausted"
    assert scalar(database, "select error_code from model_usage where agent_id=%s and outcome='budget_blocked'", a) == "budget_exhausted"


def test_other_debits_still_cannot_overdraw(database, seeded):
    a = seeded.agents["A"]
    with pytest.raises(psycopg.errors.CheckViolation):
        with database.admin() as c:
            c.execute("insert into budget_transactions(budget_id,agent_id,tx_type,amount_usd,description) "
                      "select id, agent_id, 'adjustment', -150, 'x' from budgets where agent_id=%s", (a,))


# ------------------------------------------------------------------ D-019 reinvestment
def test_reinvestment_is_capped_at_half_of_verified_net_profit(database, seeded):
    from apc.config import load_config  # noqa: F401
    from apc.engines import all_tools
    from apc.engines.skills import CapabilityEvaluator
    from apc.tools.gateway import ToolGateway, ToolRegistry
    from helpers import agent_ctx
    gw = ToolGateway(ToolRegistry(all_tools(CapabilityEvaluator(database))))
    a = agent_ctx(database, seeded, "A")
    r = gw.execute(a, "reinvest_profit", {"amount_usd": 1, "reason": "ads"})
    assert r.is_error and "50%" in r.content                     # no profit yet
    with database.admin() as c:                                  # 80 USD verified net profit
        c.execute("insert into profit_ledger(challenge_id,agent_id,entry_type,amount_usd,source_table,source_id,occurred_at) "
                  "values (%s,%s,'revenue',80,'test',gen_random_uuid(),now())", (seeded.challenge_id, seeded.agents["A"]))
    before = available(database, seeded.agents["A"])
    r = gw.execute(a, "reinvest_profit", {"amount_usd": 30, "reason": "scale the winning ad"})
    assert not r.is_error and Decimal(json.loads(r.content)["remaining_headroom_usd"]) == 10
    assert available(database, seeded.agents["A"]) == before + 30
    assert gw.execute(a, "reinvest_profit", {"amount_usd": 10.01, "reason": "more"}).is_error
    # Reinvestment is an internal transfer: net profit is unchanged.
    assert scalar(database, "select sum(amount_usd) from profit_ledger where agent_id=%s", seeded.agents["A"]) == 80
    # Another agent cannot reinvest for A.
    b = agent_ctx(database, seeded, "B")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with database.session(b.principal_id) as c:
            c.execute("select reinvest_profit(%s, 1, 'x')", (seeded.agents["A"],))
