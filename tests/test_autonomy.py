"""D-050 automatic policy: free low-risk requests decided by the system; X posts published by the platform."""
from __future__ import annotations

import io
import json
import urllib.error
import urllib.parse

import pytest
from decimal import Decimal

from apc.engines.marketing import marketing_tools
from apc.engines.x_publisher import (PRICE_PLAIN, PRICE_WITH_URL, XAccount, XAppConfig, XError, XHttp, XPublisher,
                                     compose, is_x_channel, pkce_challenge, x_length)
from apc.jobs import run_periodic
from apc.notify.telegram import ApprovalBot, TelegramSettings
from helpers import agent_ctx, scalar
from test_phase5 import SECRET, FakeTelegram, new_request, owner_on_telegram

TOOLS = {t.name: t for t in marketing_tools()}
APP = XAppConfig("cid", "csecret", "https://three-challenge-store.netlify.app/x/callback")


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

    def __call__(self, challenge_id, text):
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
    with pytest.raises(psycopg.Error):
        with database.session(seeded.owner_principal) as c:
            c.execute("select auto_decide_approvals(%s)", (seeded.challenge_id,))


# ---------------------------------------------------------------- X publishing
def test_text_rules():
    assert is_x_channel("X") and is_x_channel("twitter") and is_x_channel("X (Twitter)")
    assert not is_x_channel("Pinterest") and not is_x_channel("Xing")
    t = compose("Hello", "https://three-challenge-store.netlify.app/")
    assert t.endswith("netlify.app/") and x_length(t) == 5 + 1 + 23
    ch = pkce_challenge("v" * 64)        # S256: base64url(sha256(verifier)) without padding
    assert len(ch) == 43 and "=" not in ch and "+" not in ch and "/" not in ch


def test_x_posts_are_published_and_charged_to_the_agent(database, seeded):
    autonomy(database, auto_publish_x=True)
    fx = FakeX()
    pub = XPublisher(database, poster=fx)
    with_link = propose(database, seeded)
    plain = propose(database, seeded, link_url=None, content="Caregivers: one sheet for every medicine, every day.")
    pin = propose(database, seeded, channel="Pinterest")
    out = pub.run(seeded.challenge_id)
    assert out == {"published": 2, "failed": 0} and len(fx.texts) == 2
    r = scalar(database, "select row_to_json(m) from (select status, published_url, publish_cost_usd from marketing_posts "
                         "where id=%s) m", with_link)
    assert r["status"] == "published" and r["published_url"].startswith("https://x.com/i/web/status/")
    assert Decimal(str(r["publish_cost_usd"])) == PRICE_WITH_URL
    assert Decimal(str(scalar(database, "select publish_cost_usd from marketing_posts where id=%s", plain))) == PRICE_PLAIN
    assert scalar(database, "select status from marketing_posts where id=%s", pin) == "pending"
    spent = scalar(database, "select sum(amount_usd) from expenses where vendor='X API' and agent_id=%s", seeded.agents["B"])
    assert Decimal(str(spent)) == Decimal("0.22")   # 0.20 + 0.015 booked as 0.02 (cents, rounded up)


def test_failures_release_the_budget_and_too_long_posts_never_reach_x(database, seeded):
    autonomy(database, auto_publish_x=True)
    long_id = propose(database, seeded, content="A" * 270)
    XPublisher(database, poster=FakeX()).run(seeded.challenge_id)
    assert scalar(database, "select status from marketing_posts where id=%s", long_id) == "failed"
    bad = propose(database, seeded)
    assert XPublisher(database, poster=FakeX(fail=True)).run(seeded.challenge_id) == {"published": 0, "failed": 1}
    assert "402" in scalar(database, "select publish_error from marketing_posts where id=%s", bad)
    assert scalar(database, "select count(*) from expenses where vendor='X API'") == 0
    assert scalar(database, "select count(*) from budget_reservations where status='active'") == 0


def test_publisher_needs_the_flag_and_x_posts_skip_the_owner(database, seeded):
    owner_on_telegram(database, seeded)
    tg = FakeTelegram()
    bot = ApprovalBot(database, tg, TelegramSettings(SECRET))
    x_post = propose(database, seeded)
    pub = XPublisher(database, poster=FakeX())
    out = run_periodic(database, seeded.challenge_id, bot, x_publisher=pub)   # flag off: the owner gets it
    assert "x_posts" not in out and out["marketing_posts_sent"] == 1
    autonomy(database, auto_publish_x=True)
    propose(database, seeded, channel="Pinterest")
    second = propose(database, seeded, content="Second caregiver tracker post for X with a link.")
    out = run_periodic(database, seeded.challenge_id, bot, x_publisher=pub)
    assert out["x_posts"]["published"] == 2 and out["marketing_posts_sent"] == 1   # only Pinterest goes to the owner
    assert scalar(database, "select status from marketing_posts where id=%s", second) == "published"
    assert scalar(database, "select status from marketing_posts where id=%s", x_post) == "published"


class Resp(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): return False


class FakeXServer:
    """Plays X's OAuth 2.0 token, users/me and tweets endpoints."""
    def __init__(self):
        self.calls, self.n = [], 0

    def __call__(self, req, timeout):
        self.calls.append(req)
        url, auth = req.full_url, req.get_header("Authorization")
        if url.endswith("/oauth2/token"):
            assert auth.startswith("Basic ")
            form = dict(urllib.parse.parse_qsl(req.data.decode()))
            self.n += 1
            if form["grant_type"] == "authorization_code":
                assert form["code"] == "the-code" and len(form["code_verifier"]) >= 43
                return Resp(json.dumps({"access_token": f"at{self.n}", "refresh_token": f"rt{self.n}",
                                        "expires_in": 7200, "scope": "tweet.write"}).encode())
            assert form["grant_type"] == "refresh_token" and form["refresh_token"].startswith("rt")
            return Resp(json.dumps({"access_token": f"at{self.n}", "refresh_token": f"rt{self.n}",
                                    "expires_in": 7200}).encode())
        if url.endswith("/users/me"):
            return Resp(b'{"data":{"id":"77","username":"ThreeChallenge"}}')
        if url.endswith("/tweets"):
            if auth == "Bearer bad":
                raise urllib.error.HTTPError(url, 402, "Payment Required", {}, io.BytesIO(b'{"title":"CreditsDepleted"}'))
            return Resp(json.dumps({"data": {"id": "42", "text": json.loads(req.data)["text"]}}).encode())
        raise AssertionError(url)


def test_connect_store_account_and_post_with_refresh(database, seeded):
    srv = FakeXServer()
    acc = XAccount(database, APP, XHttp(srv))
    assert acc.link_due(seeded.challenge_id)
    url = acc.authorize_url(seeded.challenge_id)
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    assert url.startswith("https://x.com/i/oauth2/authorize?") and q["code_challenge_method"] == "S256"
    assert "tweet.write" in q["scope"] and "offline.access" in q["scope"] and q["redirect_uri"] == APP.redirect_uri
    assert not acc.link_due(seeded.challenge_id)                  # no second link within 12 hours
    with pytest.raises(XError):
        acc.complete("forged-state-forged-state-forged", "the-code")
    assert acc.complete(q["state"], "the-code") == "ThreeChallenge"
    with pytest.raises(XError):                                    # one use only
        acc.complete(q["state"], "the-code")
    stored = scalar(database, "select access_token_enc from x_accounts")
    assert "at1" not in stored                                     # encrypted at rest
    assert acc.post(seeded.challenge_id, "hello") == "42"
    with database.admin() as c:                                    # token about to expire: refreshed first
        c.execute("update x_accounts set expires_at = now() + interval '30 seconds'")
    assert acc.post(seeded.challenge_id, "again") == "42"
    assert srv.calls[-1].get_header("Authorization") == "Bearer at2"
    autonomy(database, auto_publish_x=True)
    pid = propose(database, seeded)
    assert XPublisher(database, acc).run(seeded.challenge_id)["published"] == 1
    assert scalar(database, "select published_url from marketing_posts where id=%s", pid) == \
        "https://x.com/ThreeChallenge/status/42"


def test_publisher_waits_until_the_account_is_connected(database, seeded):
    autonomy(database, auto_publish_x=True)
    acc = XAccount(database, APP, XHttp(FakeXServer()))
    assert not XPublisher(database, acc).enabled(seeded.challenge_id)


def test_tables_are_system_only(database, seeded):
    acc = XAccount(database, APP, XHttp(FakeXServer()))
    acc.authorize_url(seeded.challenge_id)
    with database.session(seeded.owner_principal) as c:
        assert c.execute("select count(*) as n from x_oauth_requests").fetchone()["n"] == 0
    with database.session(database.principal_for_agent(seeded.agents["A"])) as c:
        assert c.execute("select count(*) as n from x_accounts").fetchone()["n"] == 0


def test_http_errors_are_reported():
    def boom(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 402, "Payment Required", {}, io.BytesIO(b'{"title":"CreditsDepleted"}'))
    with pytest.raises(XError, match="402.*CreditsDepleted"):
        XHttp(boom).request("POST", "https://api.x.com/2/tweets", {})
