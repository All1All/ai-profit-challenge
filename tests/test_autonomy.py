"""D-050 automatic policy: free low-risk requests decided by the system; X posts published by the platform."""
from __future__ import annotations

import io
import json
import urllib.error
from decimal import Decimal

from apc.engines.marketing import marketing_tools
from apc.engines.x_publisher import (PRICE_PLAIN, PRICE_WITH_URL, XClient, XCredentials, XPublisher, compose,
                                     is_x_channel, oauth1_header, x_length)
from apc.jobs import run_periodic
from apc.notify.telegram import ApprovalBot, TelegramSettings
from helpers import agent_ctx, scalar
from test_phase5 import SECRET, FakeTelegram, new_request, owner_on_telegram

TOOLS = {t.name: t for t in marketing_tools()}
CREDS = XCredentials("ck", "cs", "at", "as")


def autonomy(db, **flags):
    with db.admin() as c:
        c.execute("update challenges set settings = coalesce(settings,'{}'::jsonb) || jsonb_build_object('autonomy', %s::jsonb)",
                  (json.dumps(flags),))


def propose(db, seeded, code="B", **kw):
    a = {"channel": "X", "target": "store account", "product_id": None,
         "content": "Printable caregiver medication tracker, 10 pages, instant download.",
         "link_url": "https://three-challenge-store.netlify.app/",
         "goal": "Get 20 store visits this week, measured by checkout link clicks."}
    r = TOOLS["propose_marketing_post"].handler(agent_ctx(db, seeded, code), {**a, **kw})
    assert not r.is_error, r.content
    return json.loads(r.content)["post_id"]


class FakeX:
    def __init__(self, fail=False):
        self.texts, self.fail = [], fail

    def post(self, text):
        if self.fail:
            raise RuntimeError("X API 402: no credits")
        self.texts.append(text)
        return str(1000 + len(self.texts))


# ---------------------------------------------------------------- approvals
def test_policy_off_by_default_leaves_everything_to_owner(database, seeded):
    rid = new_request(database, seeded, rtype="tool", cost=0, perm="tool:image_maker")
    run_periodic(database, seeded.challenge_id)
    assert scalar(database, "select status from approval_requests where id=%s", rid) == "pending"


def test_policy_approves_only_free_low_risk_and_records_it_as_policy(database, seeded):
    autonomy(database, auto_approve_free=True)
    free = new_request(database, seeded, rtype="tool", cost=0, perm="tool:image_maker")
    paid = new_request(database, seeded, rtype="paid_subscription", cost=15)
    cred = new_request(database, seeded, rtype="credential_access", cost=0, perm="credential:x_account")
    tool_with_cost = new_request(database, seeded, rtype="tool", cost=5, perm="tool:paid_thing")
    out = run_periodic(database, seeded.challenge_id)
    assert out["auto_approved"] == 1
    row = scalar(database, "select row_to_json(r) from (select status, decision_channel, decision_note, decided_by "
                           "from approval_requests where id=%s) r", free)
    assert row["status"] == "approved" and row["decision_channel"] == "policy"
    assert row["decision_note"] == "automatic policy D-050"
    assert row["decided_by"] != str(seeded.owner_principal)        # never recorded in the owner's name
    assert scalar(database, "select count(*) from agent_permissions where permission_code='tool:image_maker'") == 1
    for rid in (paid, cred, tool_with_cost):
        assert scalar(database, "select status from approval_requests where id=%s", rid) == "pending"


def test_only_system_can_run_the_policy(database, seeded):
    autonomy(database, auto_approve_free=True)
    import psycopg
    import pytest
    with pytest.raises(psycopg.Error):
        with database.session(seeded.owner_principal) as c:
            c.execute("select auto_decide_approvals(%s)", (seeded.challenge_id,))


# ---------------------------------------------------------------- X publishing
def test_text_rules():
    assert is_x_channel("X") and is_x_channel("twitter") and is_x_channel("X (Twitter)")
    assert not is_x_channel("Pinterest") and not is_x_channel("Xing")
    t = compose("Hello", "https://three-challenge-store.netlify.app/")
    assert t.endswith("netlify.app/") and x_length(t) == 5 + 1 + 23
    h = oauth1_header("POST", "https://api.x.com/2/tweets", CREDS, nonce="n", timestamp="1")
    assert h.startswith("OAuth ") and 'oauth_signature="' in h and "oauth_token=\"at\"" in h


def test_x_posts_are_published_and_charged_to_the_agent(database, seeded):
    autonomy(database, auto_publish_x=True)
    fx = FakeX()
    pub = XPublisher(database, fx, "ThreeChallenge")
    with_link = propose(database, seeded)
    plain = propose(database, seeded, link_url=None, content="Caregivers: one sheet for every medicine, every day.")
    pin = propose(database, seeded, channel="Pinterest")
    out = pub.run(seeded.challenge_id)
    assert out == {"published": 2, "failed": 0} and len(fx.texts) == 2
    r = scalar(database, "select row_to_json(m) from (select status, published_url, publish_cost_usd from marketing_posts "
                         "where id=%s) m", with_link)
    assert r["status"] == "published" and r["published_url"].startswith("https://x.com/ThreeChallenge/status/")
    assert Decimal(str(r["publish_cost_usd"])) == PRICE_WITH_URL
    assert Decimal(str(scalar(database, "select publish_cost_usd from marketing_posts where id=%s", plain))) == PRICE_PLAIN
    assert scalar(database, "select status from marketing_posts where id=%s", pin) == "pending"
    spent = scalar(database, "select sum(amount_usd) from expenses where vendor='X API' and agent_id=%s", seeded.agents["B"])
    assert Decimal(str(spent)) == Decimal("0.22")   # 0.20 + 0.015 booked as 0.02 (cents, rounded up)


def test_failures_release_the_budget_and_too_long_posts_never_reach_x(database, seeded):
    autonomy(database, auto_publish_x=True)
    long_id = propose(database, seeded, content="A" * 270)
    XPublisher(database, FakeX()).run(seeded.challenge_id)
    assert scalar(database, "select status from marketing_posts where id=%s", long_id) == "failed"
    bad = propose(database, seeded)
    assert XPublisher(database, FakeX(fail=True)).run(seeded.challenge_id) == {"published": 0, "failed": 1}
    assert "402" in scalar(database, "select publish_error from marketing_posts where id=%s", bad)
    assert scalar(database, "select count(*) from expenses where vendor='X API'") == 0
    assert scalar(database, "select count(*) from budget_reservations where status='active'") == 0


def test_publisher_needs_the_flag_and_x_posts_skip_the_owner(database, seeded):
    owner_on_telegram(database, seeded)
    tg = FakeTelegram()
    bot = ApprovalBot(database, tg, TelegramSettings(SECRET))
    x_post = propose(database, seeded)
    pub = XPublisher(database, FakeX())
    out = run_periodic(database, seeded.challenge_id, bot, x_publisher=pub)   # flag off: the owner gets it
    assert "x_posts" not in out and out["marketing_posts_sent"] == 1
    autonomy(database, auto_publish_x=True)
    propose(database, seeded, channel="Pinterest")
    second = propose(database, seeded, content="Second caregiver tracker post for X with a link.")
    out = run_periodic(database, seeded.challenge_id, bot, x_publisher=pub)
    assert out["x_posts"]["published"] == 2 and out["marketing_posts_sent"] == 1   # only Pinterest goes to the owner
    assert scalar(database, "select status from marketing_posts where id=%s", second) == "published"
    assert scalar(database, "select status from marketing_posts where id=%s", x_post) == "published"


def test_client_reports_x_errors():
    class Resp(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False

    ok = XClient(CREDS, opener=lambda req, timeout: Resp(b'{"data":{"id":"42","text":"hi"}}'))
    assert ok.post("hi") == "42"

    def boom(req, timeout):
        assert req.get_header("Authorization").startswith("OAuth ")
        raise urllib.error.HTTPError(req.full_url, 402, "Payment Required", {}, io.BytesIO(b'{"title":"CreditsDepleted"}'))
    try:
        XClient(CREDS, opener=boom).post("hi")
    except RuntimeError as e:
        assert "402" in str(e) and "CreditsDepleted" in str(e)
    else:
        raise AssertionError("expected RuntimeError")
