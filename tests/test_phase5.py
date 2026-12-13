"""Phase 5: scoring (D-017), Telegram approvals, Control API, daily report with recommendations."""
import hashlib
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from fastapi.testclient import TestClient

from apc.api.app import TokenAuth, create_app
from apc.engines.reports import DailyReporter
from apc.engines.scoring import ScoreInputs, ScoringEngine, compute_points
from apc.jobs import run_periodic
from apc.notify.telegram import ApprovalBot, TelegramSettings, format_approval
from helpers import scalar

OWNER_TG = 555001
SECRET = "s3cret-webhook-token"


class FakeTelegram:
    def __init__(self):
        self.calls, self._n = [], 100

    def call(self, method, payload):
        self.calls.append((method, payload))
        self._n += 1
        return {"message_id": self._n} if method == "sendMessage" else True

    def sent(self, method):
        return [p for m, p in self.calls if m == method]


def owner_on_telegram(db, seeded):
    with db.admin() as c:
        c.execute("update principals set telegram_user_id=%s where id=%s", (OWNER_TG, seeded.owner_principal))


def new_request(db, seeded, code="A", rtype="paid_subscription", cost=15, perm="integration:canva"):
    agent = seeded.agents[code]
    with db.session(db.principal_for_agent(agent)) as c:
        ws = c.execute("select workspace_id from agents where id=%s", (agent,)).fetchone()["workspace_id"]
        opp = None
        if rtype in ("budget_increase", "revenue_reinvestment"):
            opp = c.execute("insert into opportunities(agent_id,workspace_id,title,market,score_demand,score_willingness_to_pay,"
                            "score_competition,score_entry_barriers,score_startup_cost,score_time_to_revenue,score_margin,"
                            "score_recurring,score_scalability,score_skill_fit,score_legal_platform,score_risk) "
                            "values (%s,%s,'x','SA',5,5,5,5,5,5,5,5,5,5,5,5) returning id", (agent, ws)).fetchone()["id"]
            for i in range(2):
                c.execute("insert into market_research(agent_id,workspace_id,opportunity_id,topic,market,summary) "
                          "values (%s,%s,%s,%s,'SA','e')", (agent, ws, opp, f"t{i}"))
        return c.execute(
            "insert into approval_requests(challenge_id,agent_id,workspace_id,request_type,requested_resource,"
            "requested_permission_code,business_justification,current_limitation,expected_cost_usd,expected_benefit_usd,"
            "expected_benefit,alternatives,risk_level,risk_assessment,expected_implementation_time,rejection_consequences,"
            "opportunity_id) values (%s,%s,%s,%s,'Canva Pro',%s,'Mockups raise conversion on product pages',"
            "'No design tool',%s,60,'Higher conversion','[\"free tools\"]',2,'Low','1 day','Weaker mockups',%s) returning id",
            (seeded.challenge_id, agent, ws, rtype, perm, cost, opp)).fetchone()["id"]


def revenue(db, seeded, code, amount, recurring=False):
    with db.admin() as c:
        c.execute("insert into profit_ledger(challenge_id,agent_id,entry_type,amount_usd,is_recurring,source_table,source_id,occurred_at) "
                  "values (%s,%s,'revenue',%s,%s,'test',gen_random_uuid(),now())",
                  (seeded.challenge_id, seeded.agents[code], amount, recurring))


# ------------------------------------------------------------------ scoring
def test_formulas():
    full = ScoreInputs(net_profit=Decimal(600), mrr=Decimal(500), collected_revenue=Decimal(1000),
                       recurring_revenue=Decimal(1000), paying_customers=12, capital_used=Decimal(100), refunds=Decimal(0),
                       avg_rating=Decimal(5), ratings_count=3, skills_with_revenue=6, skills_without_revenue=0)
    assert sum(compute_points(full).values()) == 100
    zero = ScoreInputs(Decimal(-20), Decimal(0), Decimal(0), Decimal(0), 0, Decimal(20), Decimal(0), None, 0, 0, 1)
    p = compute_points(zero)
    assert p["points_net_profit"] == 0 and p["points_delivery_quality"] == 0 and p["points_skills"] == Decimal("0.50")
    half = compute_points(ScoreInputs(Decimal(250), Decimal(0), Decimal(400), Decimal(100), 5, Decimal(100), Decimal(40),
                                      Decimal(4), 2, 0, 0))
    assert half["points_net_profit"] == 20 and half["points_sustainability"] == 2
    assert half["points_customers_sales"] == 7 and half["points_capital_efficiency"] == 5
    assert half["points_delivery_quality"] == Decimal("6.75")       # 10 * 0.75 * (1 - 0.1)


def test_scoring_ranks_and_stores_inputs(database, seeded):
    revenue(database, seeded, "B", 300, recurring=True)
    rows = ScoringEngine(database).evaluate(seeded.challenge_id)
    assert [r["code"] for r in rows][0] == "B" and rows[0]["rank"] == 1
    assert scalar(database, "select count(*) from evaluations") == 3
    inputs = scalar(database, "select inputs from evaluations where agent_id=%s", seeded.agents["B"])
    assert inputs["net_profit"] == "300.00" and inputs["recurring_revenue"] == "300.00"
    with database.session(database.principal_for_agent(seeded.agents["A"])) as c:
        assert c.execute("select count(*) as n from evaluations").fetchone()["n"] == 1   # only its own


# ------------------------------------------------------------------ telegram
def test_pending_requests_are_sent_once_in_arabic(database, seeded):
    owner_on_telegram(database, seeded)
    new_request(database, seeded, "A", rtype="budget_increase", cost=40, perm=None)
    tg = FakeTelegram()
    bot = ApprovalBot(database, tg, TelegramSettings(SECRET))
    assert bot.notify_pending() == 1 and bot.notify_pending() == 0
    msg = tg.sent("sendMessage")[0]
    assert msg["chat_id"] == OWNER_TG and "زيادة ميزانية" in msg["text"] and "0.50x" in msg["text"]
    assert "الرصيد المتاح" in msg["text"]
    assert [b["callback_data"][-1] for b in msg["reply_markup"]["inline_keyboard"][0]] == ["a", "r", "n"]


def press(bot, req, action, user=OWNER_TG):
    return bot.handle_update({"callback_query": {"id": "cb1", "from": {"id": user}, "data": f"ap:{req}:{action}",
                                                 "message": {"message_id": 7, "chat": {"id": user}, "text": "طلب"}}})


def test_owner_decides_from_telegram_and_others_cannot(database, seeded):
    owner_on_telegram(database, seeded)
    req = new_request(database, seeded)
    tg = FakeTelegram()
    bot = ApprovalBot(database, tg, TelegramSettings(SECRET))
    assert press(bot, req, "a", user=999)["ok"] is False                   # stranger
    assert scalar(database, "select status from approval_requests where id=%s", req) == "pending"
    out = press(bot, req, "a")
    assert out["ok"] and out["decision"] == "approved"
    assert scalar(database, "select decision_channel from approval_requests where id=%s", req) == "telegram"
    assert scalar(database, "select count(*) from agent_permissions where approval_request_id=%s", req) == 1
    assert "تمت الموافقة" in tg.sent("editMessageText")[0]["text"]
    again = press(bot, req, "r")                                             # already closed
    assert again["ok"] is False and "already closed" in again["reason"]
    assert bot.handle_update({"callback_query": {"id": "x", "from": {"id": OWNER_TG}, "data": "drop table"}})["handled"] is False


def test_manager_on_telegram_cannot_approve(database, seeded):
    with database.admin() as c:
        p = c.execute("insert into principals(kind,display_name,telegram_user_id) values ('human','auditor',777) returning id").fetchone()["id"]
        c.execute("insert into principal_roles(principal_id,role_code,challenge_id) values (%s,'auditor',%s)", (p, seeded.challenge_id))
    req = new_request(database, seeded)
    out = press(ApprovalBot(database, FakeTelegram(), TelegramSettings(SECRET)), req, "a", user=777)
    assert out["ok"] is False and "owner" in out["reason"]


def test_reinvestment_approval_funds_budget(database, seeded):
    owner_on_telegram(database, seeded)
    req = new_request(database, seeded, "C", rtype="revenue_reinvestment", cost=25, perm=None)
    before = scalar(database, "select sum(amount_usd) from budget_transactions where agent_id=%s", seeded.agents["C"])
    assert press(ApprovalBot(database, FakeTelegram(), TelegramSettings(SECRET)), req, "a")["ok"]
    after = scalar(database, "select sum(amount_usd) from budget_transactions where agent_id=%s", seeded.agents["C"])
    assert after - before == 25


# ------------------------------------------------------------------ control API
def client(database, seeded, bot=None):
    owner_tok, agent_tok = "owner-token-123", "agent-a-token-456"
    auth = TokenAuth({hashlib.sha256(owner_tok.encode()).hexdigest(): seeded.owner_principal,
                      hashlib.sha256(agent_tok.encode()).hexdigest(): seeded.agent_principals["A"]})
    return TestClient(create_app(database, auth, bot)), {"Authorization": f"Bearer {owner_tok}"}, {"Authorization": f"Bearer {agent_tok}"}


def test_api_auth_rls_and_decisions(database, seeded):
    c, owner, agent = client(database, seeded)
    assert c.get("/health").json() == {"status": "ok"}
    assert c.get("/v1/overview").status_code == 401
    assert c.get("/v1/overview", headers={"Authorization": "Bearer wrong"}).status_code == 401
    codes = {a["code"] for a in c.get("/v1/overview", headers=owner).json()["agents"]}
    assert {"A", "B", "C"} <= codes
    assert {a["code"] for a in c.get("/v1/overview", headers=agent).json()["agents"]} == {"A"}
    req = new_request(database, seeded, "B")
    assert len(c.get("/v1/approvals", headers=owner).json()) == 1
    assert c.get("/v1/approvals", headers=agent).json() == []                # B's request is invisible to A
    r = c.post(f"/v1/approvals/{req}/decision", headers=agent, json={"decision": "approved"})
    assert r.status_code == 403
    r = c.post(f"/v1/approvals/{req}/decision", headers=owner, json={"decision": "rejected", "note": "use free tools"})
    assert r.status_code == 200 and scalar(database, "select status from approval_requests where id=%s", req) == "rejected"
    assert c.post(f"/v1/approvals/{req}/decision", headers=owner, json={"decision": "approved"}).status_code == 409
    assert c.post(f"/v1/approvals/{req}/decision", headers=owner, json={"decision": "maybe"}).status_code == 422


def test_webhook_requires_secret(database, seeded):
    owner_on_telegram(database, seeded)
    bot = ApprovalBot(database, FakeTelegram(), TelegramSettings(SECRET))
    c, *_ = client(database, seeded, bot)
    req = new_request(database, seeded)
    body = {"callback_query": {"id": "1", "from": {"id": OWNER_TG}, "data": f"ap:{req}:a"}}
    assert c.post("/telegram/webhook", json=body).status_code == 403
    assert c.post("/telegram/webhook", json=body, headers={"X-Telegram-Bot-Api-Secret-Token": "nope"}).status_code == 403
    r = c.post("/telegram/webhook", json=body, headers={"X-Telegram-Bot-Api-Secret-Token": SECRET})
    assert r.status_code == 200 and r.json()["ok"]


# ------------------------------------------------------------------ reports
def test_daily_report_has_ranking_and_recommendations(database, seeded):
    revenue(database, seeded, "A", 120)
    with database.admin() as c:
        c.execute("insert into budget_transactions(budget_id,agent_id,tx_type,amount_usd,description) "
                  "select id, agent_id, 'adjustment', -95, 'spent' from budgets where agent_id=%s", (seeded.agents["C"],))
    rid = DailyReporter(database).build(seeded.challenge_id)
    text = scalar(database, "select content_md from reports where id=%s", rid)
    assert text.index("الوكيل A") < text.index("الوكيل B")
    assert "توصياتي" in text and "رصيد الوكيل C منخفض" in text


def test_periodic_job_sends_one_report_per_day(database, seeded):
    owner_on_telegram(database, seeded)
    tg = FakeTelegram()
    bot = ApprovalBot(database, tg, TelegramSettings(SECRET))
    evening = datetime.now(timezone.utc).replace(hour=18, minute=0, second=0, microsecond=0)
    first = run_periodic(database, seeded.challenge_id, bot, evening)
    assert "daily_report" in first and len(first["scheduled"]) == 13
    second = run_periodic(database, seeded.challenge_id, bot, evening + timedelta(minutes=5))
    assert "daily_report" not in second and second["scheduled"] == []
    reports = [p for p in tg.sent("sendMessage") if "التقرير اليومي" in p["text"]]
    assert len(reports) == 1
    assert scalar(database, "select delivered_telegram_at is not null from reports where id=%s", first["daily_report"])
