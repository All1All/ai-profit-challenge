"""Polar integration (D-046/D-047): signatures, order booking, refunds, product publishing, policy."""
from __future__ import annotations

import json
import time
from decimal import Decimal

from fastapi.testclient import TestClient

from apc.api.app import TokenAuth, create_app
from apc.engines.product_policy import file_violation, policy_violation
from apc.engines.products import product_tools
from apc.engines.strategy import business_snapshot
from apc.payments.polar import PolarError, PolarWebhooks, UploadFile, sign, verify_signature
from apc.runtime import prompts
from apc.runtime.owner_setup import awaiting_owner_setup
from helpers import agent_ctx, scalar

SECRET = "polar_whs_test_secret_value"


class FakePolar:
    environment = "sandbox"

    def __init__(self, orders=None, fail=False):
        self.orders, self.fail, self.published = orders or {}, fail, []

    def publish_digital_product(self, *, name, description, price_cents, files, metadata):
        if self.fail:
            raise PolarError("Polar POST /v1/products/ failed: 422")
        self.published.append({"name": name, "price_cents": price_cents, "files": files, "metadata": metadata})
        n = len(self.published)
        return {"product_id": f"prod_{n}", "checkout_url": f"https://sandbox.polar.sh/checkout/link_{n}", "benefit_id": "b"}

    def get_order(self, order_id):
        if order_id not in self.orders:
            raise PolarError("Polar GET failed: 404")
        return self.orders[order_id]


class FakeSandbox:
    def __init__(self, files):
        self.files = files

    def read_file(self, path, *, max_bytes):
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]


def _register(db, seeded, code="A", product_id="prod_1", price="19.00"):
    with db.admin() as c:
        a = c.execute("select id, workspace_id from agents where code=%s", (code,)).fetchone()
        c.execute("insert into agent_products(agent_id,workspace_id,environment,provider_product_id,checkout_url,name,"
                  "description,price_usd) values (%s,%s,'sandbox',%s,'https://x.test/c',%s,%s,%s)",
                  (a["id"], a["workspace_id"], product_id, "Wedding planner printable kit",
                   "Printable planner pages for couples planning a wedding in Riyadh.", price))


def _order(order_id="ord_1", product_id="prod_1", net=1900, fee=145, email="buyer@example.com", **kw):
    return {"id": order_id, "status": "paid", "paid": True, "currency": "usd", "net_amount": net,
            "platform_fee_amount": fee, "platform_fee_currency": "usd", "product_id": product_id,
            "created_at": "2026-12-16T10:00:00Z", "customer": {"email": email, "billing_address": {"country": "SA"}},
            "refunded_amount": 0, **kw}


# ------------------------------------------------------------------ signatures
def test_signature_accepts_valid_and_rejects_tampered_or_old():
    body = b'{"type":"order.paid","data":{}}'
    ts = int(time.time())
    h = {"webhook-id": "evt_1", "webhook-timestamp": str(ts), "webhook-signature": sign(body, SECRET, "evt_1", ts)}
    assert verify_signature(body, h, SECRET)
    assert not verify_signature(body + b" ", h, SECRET)
    assert not verify_signature(body, h, "other-secret")
    assert not verify_signature(body, {**h, "webhook-id": "evt_2"}, SECRET)
    assert not verify_signature(body, h, SECRET, now=ts + 6 * 60)
    assert not verify_signature(body, {k: v for k, v in h.items() if k != "webhook-signature"}, SECRET)
    assert not verify_signature(body, h, "")


# ------------------------------------------------------------------ orders
def test_paid_order_is_booked_verified_to_the_product_owner(database, seeded):
    _register(database, seeded)
    hooks = PolarWebhooks(database, FakePolar({"ord_1": _order()}))
    out = hooks.handle("evt_1", {"type": "order.paid", "data": _order()})
    assert out["outcome"] == "verified" and out["agent_code"] == "A"
    with database.admin() as c:
        s = c.execute("select * from sales where provider_payment_id='ord_1'").fetchone()
        ledger = c.execute("select entry_type, amount_usd from profit_ledger where source_id=%s order by entry_type",
                           (s["id"],)).fetchall()
        cust = c.execute("select * from customers where id=%s", (s["customer_id"],)).fetchone()
    assert s["agent_id"] == __import__("uuid").UUID(seeded.agents["A"])
    assert (s["status"], s["verification_status"], s["gross_amount_usd"], s["fee_amount_usd"]) == \
        ("collected", "verified", Decimal("19.00"), Decimal("1.45"))
    assert s["verification_evidence"]["api_confirmed"] is True
    assert [(r["entry_type"], r["amount_usd"]) for r in ledger] == [("payment_fee", Decimal("-1.45")),
                                                                   ("revenue", Decimal("19.00"))]
    assert "@" not in cust["display_name"] and cust["country"] == "SA" and len(cust["contact_email_hash"]) == 64
    # The same delivery again, and the same order under a new event id, change nothing.
    assert hooks.handle("evt_1", {"type": "order.paid", "data": _order()})["outcome"] == "duplicate_event"
    assert hooks.handle("evt_2", {"type": "order.paid", "data": _order()})["outcome"] == "duplicate_sale"
    assert scalar(database, "select count(*) from sales") == 1
    assert scalar(database, "select count(*) from webhook_events") == 2


def test_order_not_confirmed_by_api_stays_unverified(database, seeded):
    _register(database, seeded)
    # No API token: collected, but left for the financial controller.
    out = PolarWebhooks(database, None).handle("evt_1", {"type": "order.paid", "data": _order()})
    assert out["outcome"] == "collected_unverified"
    # API disagrees on the amount.
    out = PolarWebhooks(database, FakePolar({"ord_2": _order("ord_2", net=100)})).handle(
        "evt_2", {"type": "order.paid", "data": _order("ord_2")})
    assert out["outcome"] == "collected_unverified"
    assert scalar(database, "select count(*) from sales where verification_status='unverified' and status='collected'") == 2
    assert scalar(database, "select count(*) from profit_ledger where entry_type='revenue'") == 0


def test_unknown_product_and_missing_fee_are_handled(database, seeded):
    hooks = PolarWebhooks(database, FakePolar())
    assert hooks.handle("evt_1", {"type": "order.paid", "data": _order(product_id="prod_x")})["outcome"] == "test_order_unconfirmed"
    assert scalar(database, "select count(*) from sales") == 0
    _register(database, seeded)
    o = _order(platform_fee_amount=None)
    out = PolarWebhooks(database, FakePolar({"ord_1": o})).handle("evt_2", {"type": "order.paid", "data": o})
    assert out["outcome"] == "verified"
    # Conservative estimate: 6.5% of 19.00 + 0.50 = 1.73
    assert scalar(database, "select fee_amount_usd from sales") == Decimal("1.73")
    assert scalar(database, "select verification_evidence->>'fee_estimated' from sales") == "true"
    assert hooks.handle("evt_3", {"type": "checkout.created", "data": {"id": "x"}})["outcome"] == "ignored"


def test_refunds_book_only_the_new_amount(database, seeded):
    _register(database, seeded)
    hooks = PolarWebhooks(database, FakePolar({"ord_1": _order()}))
    hooks.handle("evt_1", {"type": "order.paid", "data": _order()})
    assert hooks.handle("evt_2", {"type": "order.refunded", "data": _order(refunded_amount=500)})["outcome"] == "refund_recorded"
    assert hooks.handle("evt_3", {"type": "order.updated", "data": _order(refunded_amount=500)})["outcome"] == "refund_already_recorded"
    assert hooks.handle("evt_4", {"type": "order.refunded", "data": _order(refunded_amount=1900)})["outcome"] == "refund_recorded"
    assert scalar(database, "select status from sales") == "refunded"
    assert scalar(database, "select sum(amount_usd) from profit_ledger where entry_type='refund'") == Decimal("-19.00")


def test_owner_gets_an_arabic_notice_for_a_sale(database, seeded):
    _register(database, seeded)
    sent = []
    PolarWebhooks(database, FakePolar({"ord_1": _order()}), notify=lambda ch, t: sent.append(t)).handle(
        "evt_1", {"type": "order.paid", "data": _order()})
    assert len(sent) == 1 and "بيع جديد موثّق" in sent[0] and "19.00" in sent[0]


# ------------------------------------------------------------------ API
def test_polar_webhook_route_checks_the_signature(database, seeded):
    _register(database, seeded)
    hooks = PolarWebhooks(database, FakePolar({"ord_1": _order()}))
    c = TestClient(create_app(database, TokenAuth({}), polar=hooks, polar_webhook_secret=SECRET))
    body = json.dumps({"type": "order.paid", "data": _order()}).encode()
    ts = int(time.time())
    good = {"webhook-id": "evt_9", "webhook-timestamp": str(ts), "webhook-signature": sign(body, SECRET, "evt_9", ts),
            "content-type": "application/json"}
    assert c.post("/webhooks/polar", content=body, headers={**good, "webhook-signature": "v1,AAAA"}).status_code == 403
    assert scalar(database, "select count(*) from sales") == 0
    r = c.post("/webhooks/polar", content=body, headers=good)
    assert r.status_code == 202 and r.json()["outcome"] == "verified"
    no_polar = TestClient(create_app(database, TokenAuth({})))
    assert no_polar.post("/webhooks/polar", content=body, headers=good).status_code == 403


# ------------------------------------------------------------------ publishing
def _publish_spec(client):
    return next(t for t in product_tools(lambda: client) if t.name == "publish_product")


def _args(**kw):
    return {"name": "Riyadh wedding planner printable kit",
            "description": "Printable checklist and budget pages for couples planning a wedding in Riyadh.",
            "price_usd": 12, "file_paths": ["out/kit.pdf"], "project_id": None, **kw}


def test_publish_product_creates_and_registers_it(database, seeded):
    fake = FakePolar()
    ctx = agent_ctx(database, seeded, "B")
    ctx.sandbox = FakeSandbox({"out/kit.pdf": b"%PDF-1.4 test"})
    res = _publish_spec(fake).handler(ctx, _args())
    assert not res.is_error, res.content
    out = json.loads(res.content)
    assert out["checkout_url"].startswith("https://") and out["environment"] == "sandbox"
    p = fake.published[0]
    assert p["price_cents"] == 1200 and p["metadata"]["apc_agent_code"] == "B"
    assert p["files"] == [UploadFile("kit.pdf", "application/pdf", b"%PDF-1.4 test")]
    assert scalar(database, "select count(*) from agent_products where provider_product_id='prod_1'") == 1
    listed = json.loads(next(t for t in product_tools(lambda: fake) if t.name == "list_my_products").handler(ctx, {}).content)
    assert [r["name"] for r in listed] == ["Riyadh wedding planner printable kit"]
    # Another agent does not see it.
    other = next(t for t in product_tools(lambda: fake) if t.name == "list_my_products").handler(
        agent_ctx(database, seeded, "A"), {})
    assert json.loads(other.content) == []


def test_publish_product_refusals(database, seeded):
    fake = FakePolar()
    ctx = agent_ctx(database, seeded, "A")
    ctx.sandbox = FakeSandbox({"out/kit.pdf": b"x"})
    spec = _publish_spec(fake)
    for bad in (_args(name="Saudi CV and LinkedIn pack"), _args(description="Qudurat question bank with 500 past questions"),
                _args(file_paths=["../etc/passwd.pdf"]), _args(file_paths=["out/book.epub"]),
                _args(file_paths=["out/missing.pdf"]),
                _args(name="Freelance services for SMEs", description="I will design your logo as a custom freelance service.")):
        res = spec.handler(ctx, bad)
        assert res.is_error, bad
    assert fake.published == []
    assert "not connected" in _publish_spec(None).handler(ctx, _args()).content
    res = _publish_spec(FakePolar(fail=True)).handler(ctx, _args())
    assert res.is_error and "Polar refused" in res.content
    assert scalar(database, "select count(*) from agent_products") == 0


def test_agents_cannot_register_products_themselves(database, seeded):
    ctx = agent_ctx(database, seeded, "A")
    import psycopg
    import pytest
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with database.session(ctx.principal_id) as c:
            c.execute("insert into agent_products(agent_id,workspace_id,environment,provider_product_id,name,description,"
                      "price_usd) values (%s,%s,'sandbox','prod_fake','Fake product','A fake product registered by hand.',5)",
                      (str(ctx.agent_id), str(ctx.workspace_id)))


def test_policy_screen_lets_ordinary_products_through():
    for ok in ("Step-by-step onboarding checklist for Saudi SMEs", "Proposal template kit for consulting firms",
               "Supplier sourcing report template (PDF)", "Kids Arabic letters printable worksheets"):
        assert policy_violation(ok) is None, ok
    assert file_violation("out/kit.zip") is None and file_violation("/abs/kit.zip")
    # D-049: the owner's own lines are open to agents now.
    assert policy_violation("Excel budget tracker for clinics") is None and file_violation("out/tracker.xlsx") is None


# ------------------------------------------------------------------ owner setup visibility
def test_agent_sees_approved_requests_that_wait_for_the_owner(database, seeded):
    ctx = agent_ctx(database, seeded, "B")
    with database.admin() as c:
        c.execute("insert into approval_requests(agent_id,workspace_id,challenge_id,request_type,requested_resource,"
                  "business_justification,current_limitation,expected_cost_usd,expected_benefit,alternatives,risk_level,"
                  "risk_assessment,expected_implementation_time,rejection_consequences,status,decided_by,decided_at,decision_channel) "
                  "values (%s,%s,%s,'credential_access','Etsy seller account','sell printable planners to global buyers','no shop',0,'sales',"
                  "'[\"gumroad\"]'::jsonb,2,'low','1 day','no sales','approved',%s,now(),'telegram')",
                  (str(ctx.agent_id), str(ctx.workspace_id), str(ctx.challenge_id), seeded.owner_principal))
    snap = business_snapshot(database, ctx.principal_id, ctx.agent_id)
    waiting = snap["approved_awaiting_owner_setup"]
    assert waiting and waiting["requests"][0]["requested_resource"] == "Etsy seller account"
    assert "NOT ready" in waiting["note"]
    with database.session(ctx.principal_id) as c:
        rows = awaiting_owner_setup(c, ctx.agent_id)
    msg = prompts.task_message({"task_type": "general", "priority": 3, "title": "t"}, budget=None, memories=[],
                               shared=[], strategy=None, now_iso="2026-12-16T00:00:00Z", owner_setup=rows)
    assert "Etsy seller account" in msg and "NOT ready" in msg
    assert business_snapshot(database, agent_ctx(database, seeded, "A").principal_id,
                             seeded.agents["A"])["approved_awaiting_owner_setup"] is None


def test_prompt_names_polar_as_the_only_channel():
    assert "Polar" in prompts.COMMON_RULES and "exam prep" in prompts.COMMON_RULES
    assert "request_approval (credential_access)" in prompts.COMMON_RULES


def test_owner_test_product_is_confirmed_but_never_booked(database, seeded):
    o = _order(product_id="prod_test", net=500, fee=None)
    sent = []
    hooks = PolarWebhooks(database, FakePolar({"ord_1": o}), notify=lambda ch, t: sent.append(t),
                          test_product_ids=frozenset({"prod_test"}))
    assert hooks.handle("evt_1", {"type": "order.paid", "data": o})["outcome"] == "test_order_confirmed"
    assert hooks.handle("evt_2", {"type": "order.refunded", "data": {**o, "refunded_amount": 500}})["outcome"] == "test_order_event"
    assert scalar(database, "select count(*) from sales") == 0
    assert scalar(database, "select count(*) from customers") == 0
    assert len(sent) == 1 and "لم يُحسب ربحاً" in sent[0]
    bad = PolarWebhooks(database, FakePolar(), test_product_ids=frozenset({"prod_test"}))
    assert bad.handle("evt_3", {"type": "order.paid", "data": {**o, "id": "ord_2"}})["outcome"] == "test_order_unconfirmed"


def test_publish_accepts_workspace_prefix_and_checks_project_id(database, seeded):
    fake = FakePolar()
    ctx = agent_ctx(database, seeded, "C")
    ctx.sandbox = FakeSandbox({"out/kit.pdf": b"%PDF"})
    spec = _publish_spec(fake)
    assert spec.handler(ctx, _args(project_id="22bac1c3")).is_error
    assert spec.handler(ctx, _args(name="x" * 65)).is_error
    res = spec.handler(ctx, _args(file_paths=["/workspace/out/kit.pdf"]))
    assert not res.is_error, res.content
