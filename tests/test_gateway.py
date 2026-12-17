import json
from decimal import Decimal

from apc.tools.base import ToolResult, ToolSpec, schema
from apc.tools.builtin import SCORE_FIELDS, builtin_tools
from apc.tools.gateway import ToolGateway, ToolRegistry, redact
from helpers import add_task, agent_ctx, scalar


def gw(specs=None, clock=None):
    reg = ToolRegistry(specs or builtin_tools())
    return ToolGateway(reg, clock=clock) if clock else ToolGateway(reg)


def test_unknown_tool_and_invalid_input(database, seeded):
    ctx = agent_ctx(database, seeded)
    g = gw()
    assert g.execute(ctx, "nope", {}).is_error
    r = g.execute(ctx, "remember", {"memory_type": "semantic", "content": "x", "importance": 9, "key": None})
    assert r.is_error and "Invalid input" in r.content


def test_memory_is_private(database, seeded):
    g = gw()
    a, b = agent_ctx(database, seeded, "A"), agent_ctx(database, seeded, "B")
    assert not g.execute(a, "remember", {"memory_type": "semantic", "content": "Secret pricing plan",
                                         "importance": 5, "key": "pricing"}).is_error
    # upsert by key
    g.execute(a, "remember", {"memory_type": "semantic", "content": "Updated pricing plan", "importance": 5, "key": "pricing"})
    mine = json.loads(g.execute(a, "recall", {"query": "pricing", "limit": 10}).content)
    assert [m["content"] for m in mine] == ["Updated pricing plan"]
    assert json.loads(g.execute(b, "recall", {"query": None, "limit": 10}).content) == []


def test_permission_denied_is_audited(database, seeded):
    ctx = agent_ctx(database, seeded)
    with database.admin() as c:
        c.execute("update agent_permissions set revoked_at=now() where agent_id=%s and permission_code='tool:remember'",
                  (seeded.agents["A"],))
    r = gw().execute(ctx, "remember", {"memory_type": "semantic", "content": "x", "importance": 3, "key": None})
    assert r.is_error and "request_approval" in r.content
    assert scalar(database, "select count(*) from audit_logs where table_name='event:tool_denied'") == 1
    assert "remember" not in [t.name for t in gw().tools_for(ctx, "competitor")]


def test_manager_cannot_use_competitor_tools(database, seeded):
    ctx = agent_ctx(database, seeded, "M")
    names = {t.name for t in gw().tools_for(ctx, "manager")}
    assert "record_opportunity" not in names and "remember" in names


def paid_spec(cost_ok=True):
    def handler(ctx, a):
        if not cost_ok:
            raise RuntimeError("vendor down")
        return ToolResult("bought", actual_cost_usd=Decimal("7.25"))
    return ToolSpec("buy_domain", "Buy a domain", schema({"domain": {"type": "string"}}), handler,
                    cost_usd=lambda a: Decimal("12.00"), vendor="Registrar")


def test_paid_tool_reserves_then_settles_actual_cost(database, seeded):
    ctx = agent_ctx(database, seeded)
    with database.admin() as c:
        c.execute("insert into agent_permissions(agent_id,workspace_id,permission_code,resource_type,max_risk_level) "
                  "values (%s,%s,'tool:buy_domain','tool',1)", (ctx.agent_id, ctx.workspace_id))
    assert not gw([paid_spec()]).execute(ctx, "buy_domain", {"domain": "x.com"}).is_error
    assert scalar(database, "select sum(amount_usd) from budget_transactions where agent_id=%s", ctx.agent_id) == Decimal("92.75")
    assert scalar(database, "select amount_usd from profit_ledger where agent_id=%s", ctx.agent_id) == Decimal("-7.25")
    # failure releases the reservation and spends nothing
    assert gw([paid_spec(False)]).execute(ctx, "buy_domain", {"domain": "y.com"}).is_error
    assert scalar(database, "select count(*) from budget_reservations where status='active'") == 0
    assert scalar(database, "select sum(amount_usd) from budget_transactions where agent_id=%s", ctx.agent_id) == Decimal("92.75")


def test_paid_tool_blocked_when_budget_insufficient(database, seeded):
    ctx = agent_ctx(database, seeded)
    with database.admin() as c:
        c.execute("insert into agent_permissions(agent_id,workspace_id,permission_code,resource_type,max_risk_level) "
                  "values (%s,%s,'tool:buy_domain','tool',1)", (ctx.agent_id, ctx.workspace_id))
    spec = paid_spec()
    spec.cost_usd = lambda a: Decimal("150")
    r = gw([spec]).execute(ctx, "buy_domain", {"domain": "x.com"})
    assert r.is_error and "insufficient budget" in r.content


def test_rate_limit(database, seeded):
    ctx = agent_ctx(database, seeded)
    t = [0.0]
    specs = builtin_tools()
    for s in specs:
        s.rate_limit_per_hour = 2
    g = gw(specs, clock=lambda: t[0])
    args = {"query": None, "limit": 1}
    assert not g.execute(ctx, "recall", args).is_error
    assert not g.execute(ctx, "recall", args).is_error
    assert "Rate limit" in g.execute(ctx, "recall", args).content
    t[0] = 3601
    assert not g.execute(ctx, "recall", args).is_error


def test_request_approval_pauses_task(database, seeded):
    task = add_task(database, seeded)
    ctx = agent_ctx(database, seeded, task_id=task)
    req = {
        "request_type": "budget_increase", "requested_resource": "USD 40 for ads", "requested_permission_code": None,
        "duration_days": None, "business_justification": "Landing page converts at 4% from organic; ads would scale it.",
        "current_limitation": "Budget nearly used", "expected_cost_usd": 40, "expected_benefit_usd": 120,
        "expected_benefit": "~4 extra sales", "alternatives": ["organic only"], "risk_level": 2,
        "risk_assessment": "Ads may not convert", "expected_implementation_time": "1 day",
        "rejection_consequences": "Slower growth", "block_current_task": True, "opportunity_id": None}
    # A budget request needs a researched opportunity (owner rule with D-022).
    r = gw().execute(ctx, "request_approval", req)
    assert r.is_error and "opportunity" in r.content
    opp = json.loads(gw().execute(ctx, "record_opportunity", {
        "title": "Ads for templates", "description": "d", "market": "SA", "business_model": "products",
        "realistic_customers_30d": 4, "scores": {f: 6 for f in SCORE_FIELDS}}).content)["id"]
    r = gw().execute(ctx, "request_approval", {**req, "opportunity_id": str(opp)})
    assert r.is_error and "2 research records" in r.content
    for i in range(2):
        gw().execute(ctx, "record_research", {"topic": f"t{i}", "market": "SA", "summary": "s", "source_url": None,
                                              "source_type": "web", "confidence": 3, "opportunity_id": str(opp),
                                              "shareable": False})
    r = gw().execute(ctx, "request_approval", {**req, "opportunity_id": str(opp)})
    assert not r.is_error and r.task_state == "waiting_approval"
    assert json.loads(r.content)["expected_roi"] == "2.00"
    assert scalar(database, "select status from tasks where id=%s", task) == "waiting_approval"


def test_redaction():
    assert redact({"api_key": "sk-1", "nested": {"Authorization": "Bearer x", "ok": 1}}) == \
        {"api_key": "[REDACTED]", "nested": {"Authorization": "[REDACTED]", "ok": 1}}


def test_manager_overview_sees_every_competitor_read_only(database, seeded):
    ctx = agent_ctx(database, seeded, "M")
    g = gw()
    assert "competition_overview" in {t.name for t in g.tools_for(ctx, "manager")}
    r = g.execute(ctx, "competition_overview", {})
    assert not r.is_error, r.content
    data = json.loads(r.content)
    assert [a["code"] for a in data["agents"]] == ["A", "B", "C"]
    assert all(a.get("agent_id") for a in data["agents"]), "manager must see verified numbers for each agent"
    competitor = agent_ctx(database, seeded, "A")
    assert "competition_overview" not in {t.name for t in g.tools_for(competitor, "competitor")}
