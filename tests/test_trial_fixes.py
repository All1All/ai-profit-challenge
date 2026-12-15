"""D-045: fixes found in the first 24h staging trial (D-043)."""
from datetime import datetime, timedelta, timezone

from apc.config import load_config
from apc.engines.market_guard import off_market
from apc.engines.reports import recommendations
from apc.engines.scheduler import Scheduler
from apc.notify.telegram import ApprovalBot, TelegramSettings
from helpers import agent_ctx, scalar
from test_engines import SCORES, call, research, setup
from test_phase5 import SECRET, FakeTelegram, new_request, owner_on_telegram, press


def test_market_guard_flags_south_africa_only():
    assert off_market("SA freelancer provisional tax (IRP6) tracker")
    assert off_market("Study pack", "for matric rewrites, priced R50-R99")
    assert off_market(None, "B-BBEE procurement spend workbook for QSEs")
    assert off_market("Etimad tender review for KSA SMEs", "Saudi Arabia, ZATCA e-invoicing") is None
    assert off_market("Brand kit for Riyadh cafes", "global and Saudi customers") is None


def test_south_africa_opportunity_cannot_be_recorded_or_selected(database, seeded):
    gw, _ = setup(database)
    a = agent_ctx(database, seeded, "A")
    r, _ = call(gw, a, "record_opportunity", {"title": "VAT201 reconciliation for SA SMEs", "description": "SARS filings",
                                              "market": "SA", "business_model": "service", "realistic_customers_30d": 3,
                                              "scores": SCORES})
    assert r.is_error and "Saudi Arabia" in r.content
    # An older row recorded before the guard (as in the trial) cannot be selected either.
    with database.session(a.principal_id) as c:
        ws = c.execute("select workspace_id from agents where id=%s", (a.agent_id,)).fetchone()["workspace_id"]
        opp = c.execute("insert into opportunities(agent_id,workspace_id,title,description,market,score_demand,"
                        "score_willingness_to_pay,score_competition,score_entry_barriers,score_startup_cost,"
                        "score_time_to_revenue,score_margin,score_recurring,score_scalability,score_skill_fit,"
                        "score_legal_platform,score_risk,realistic_customers_30d) values (%s,%s,'IRP6 tracker',"
                        "'South African freelancers','SA',7,7,7,7,7,7,7,7,7,7,7,7,3) returning id",
                        (a.agent_id, ws)).fetchone()["id"]
    research(gw, a, opp, 2)
    r, _ = call(gw, a, "select_opportunity", {"opportunity_id": str(opp), "reason": "best"})
    assert r.is_error and "South Africa" in r.content
    assert scalar(database, "select status from opportunities where id=%s", opp) == "identified"


def test_coding_route_defaults_to_sonnet():
    cfg = load_config()
    assert cfg.route("coding").model == "claude-sonnet-5-5"
    assert cfg.route("strategy").model == "claude-opus-5-5"


def test_every_pending_approval_becomes_a_recommendation():
    far = datetime.now(timezone.utc) + timedelta(days=6)
    recs = recommendations([], [{"code": "B", "request_type": "credential_access", "expires_at": far}], 1)
    assert len(recs) == 1 and "الوكيل B" in recs[0]
    assert recommendations([], [], 1) == ["لا إجراء مطلوب منك اليوم. استمر في المتابعة."]


def test_work_sessions_only_when_agent_is_idle(database, seeded):
    noon = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)
    s = Scheduler(database)
    first = s.run(seeded.challenge_id, noon)
    assert not any("work_session" in k for k in first.created)          # daily tasks still queued: busy
    with database.admin() as c:
        c.execute("update tasks set status='done' where agent_id=%s", (seeded.agents["A"],))
    created = s.run(seeded.challenge_id, noon).created
    assert created == [f"A:daily:work_session:{noon.date().isoformat()}:06"]  # one at a time, only for idle A
    assert s.run(seeded.challenge_id, noon).created == []


def test_owner_gets_setup_steps_after_approving_an_account(database, seeded):
    owner_on_telegram(database, seeded)
    tg = FakeTelegram()
    bot = ApprovalBot(database, tg, TelegramSettings(SECRET))
    req = new_request(database, seeded, rtype="credential_access", cost=0, perm="credential:etsy")
    assert press(bot, req, "a")["ok"]
    notes = [m["text"] for m in tg.sent("sendMessage")]
    assert len(notes) == 1 and "التنفيذ يحتاجك" in notes[0] and "الوكيل A" in notes[0]
    tool = new_request(database, seeded, rtype="tool", cost=0, perm="tool:pytest")
    assert press(bot, tool, "a")["ok"]
    assert len(tg.sent("sendMessage")) == 1                              # a tool approval needs nothing from the owner
