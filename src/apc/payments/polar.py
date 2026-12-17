"""Polar: the single sales and payment channel (D-046).

Three parts:
  * verify_signature  - Standard Webhooks check of an incoming request (same rules as polar-sdk
                        1.6.0 polar/webhooks.py: HMAC-SHA256 over "id.timestamp.body", 5 minute
                        tolerance, key = the secret's bytes or its base64 decoding).
  * PolarClient       - the few REST calls the platform makes with the owner's organization token:
                        upload a file, create a downloadables benefit, a one-time product, attach
                        the benefit, create a checkout link, read an order back.
  * PolarWebhooks     - books order.paid / order.refunded to the agent that owns the product.

Money: Polar amounts are integer cents. Revenue counted for an agent is the order's net_amount
(after discounts, before tax: Polar is the merchant of record and remits the tax). The fee is
Polar's platform_fee_amount; when the order does not carry it, a conservative estimate is used
and flagged. A sale is verified automatically only when the order, read back from the Polar API
with the platform's token, confirms it was paid for that product and amount; otherwise it is
recorded as collected and left for the financial controller to verify.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import math
import os
import time
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Callable

import httpx
import psycopg

log = logging.getLogger(__name__)

HOSTS = {"production": "https://api.polar.sh", "sandbox": "https://sandbox-api.polar.sh"}
TOLERANCE_S = 5 * 60
PART_BYTES = 10 * 1024 * 1024
# Polar Starter plan, 2026-12-16: 5% + 50c, plus 1.5% for cards issued outside the US.
EST_FEE_RATE, EST_FEE_FIXED_CENTS = Decimal("0.065"), 50


# ---------------------------------------------------------------- signatures
def _keys(secret: str) -> list[bytes]:
    keys = [secret.encode()]
    rest = secret.removeprefix("whsec_")
    try:
        decoded = base64.b64decode(rest + "=" * (-len(rest) % 4), validate=True)
    except (binascii.Error, ValueError):
        return keys
    if decoded and decoded != keys[0]:
        keys.append(decoded)
    return keys


def verify_signature(body: bytes, headers: dict[str, str], secret: str, *, now: float | None = None) -> bool:
    if not secret:
        return False
    h = {k.lower(): v for k, v in headers.items()}
    wid, ts, sigs = h.get("webhook-id"), h.get("webhook-timestamp"), h.get("webhook-signature")
    if not wid or not ts or not sigs:
        return False
    try:
        t = float(ts)
        text = body.decode()
    except (ValueError, UnicodeDecodeError):
        return False
    now = time.time() if now is None else now
    if not math.isfinite(t) or abs(now - t) > TOLERANCE_S:
        return False
    signed = f"{wid}.{math.floor(t)}.{text}".encode()
    for key in _keys(secret):
        expected = hmac.new(key, signed, hashlib.sha256).digest()
        for item in sigs.split():
            version, sep, sig = item.partition(",")
            if version != "v1" or not sep:
                continue
            try:
                if hmac.compare_digest(expected, base64.b64decode(sig, validate=True)):
                    return True
            except (binascii.Error, ValueError):
                continue
    return False


def sign(body: bytes, secret: str, webhook_id: str, timestamp: int) -> str:
    """Signature header value for a body (used by tests and local replays)."""
    mac = hmac.new(_keys(secret)[0], f"{webhook_id}.{timestamp}.{body.decode()}".encode(), hashlib.sha256).digest()
    return "v1," + base64.b64encode(mac).decode()


# ---------------------------------------------------------------- REST client
class PolarError(RuntimeError):
    pass


@dataclass
class UploadFile:
    name: str
    mime_type: str
    data: bytes


class PolarClient:
    def __init__(self, token: str, environment: str = "sandbox", *, http: httpx.Client | None = None):
        if environment not in HOSTS:
            raise ValueError(f"unknown Polar environment {environment!r}")
        self.environment = environment
        self.http = http or httpx.Client(timeout=60)
        self._base = HOSTS[environment]
        self._auth = {"Authorization": f"Bearer {token}"}

    @classmethod
    def from_env(cls) -> "PolarClient | None":
        token = os.environ.get("POLAR_ACCESS_TOKEN")
        if not token:
            return None
        return cls(token, os.environ.get("POLAR_ENVIRONMENT", "sandbox"))

    def _req(self, method: str, path: str, body: dict | None = None) -> dict[str, Any]:
        r = self.http.request(method, self._base + path, json=body, headers=self._auth)
        if r.status_code >= 400:
            # Never echo the token; the body is Polar's validation message.
            raise PolarError(f"Polar {method} {path} failed: {r.status_code} {r.text[:500]}")
        return r.json() if r.content else {}

    def upload_file(self, f: UploadFile) -> str:
        size = len(f.data)
        parts, chunks = [], []
        for i, start in enumerate(range(0, size, PART_BYTES), start=1):
            chunk = f.data[start:start + PART_BYTES]
            parts.append({"number": i, "chunk_start": start, "chunk_end": start + len(chunk),
                          "checksum_sha256_base64": base64.b64encode(hashlib.sha256(chunk).digest()).decode()})
            chunks.append(chunk)
        created = self._req("POST", "/v1/files/", {
            "name": f.name, "mime_type": f.mime_type, "size": size, "service": "downloadable",
            "checksum_sha256_base64": base64.b64encode(hashlib.sha256(f.data).digest()).decode(),
            "upload": {"parts": parts}})
        done = []
        for part, chunk in zip(created["upload"]["parts"], chunks):
            r = self.http.put(part["url"], content=chunk, headers=part.get("headers") or {})
            if r.status_code >= 400:
                raise PolarError(f"upload of part {part['number']} failed: {r.status_code}")
            done.append({"number": part["number"], "checksum_etag": r.headers.get("etag", ""),
                         "checksum_sha256_base64": part.get("checksum_sha256_base64")})
        self._req("POST", f"/v1/files/{created['id']}/uploaded",
                  {"id": created["upload"]["id"], "path": created["upload"]["path"], "parts": done})
        return created["id"]

    def publish_digital_product(self, *, name: str, description: str, price_cents: int, files: list[UploadFile],
                                metadata: dict[str, str]) -> dict[str, str]:
        """File(s) -> downloadables benefit -> one-time product -> checkout link."""
        file_ids = [self.upload_file(f) for f in files]
        benefit = self._req("POST", "/v1/benefits/", {
            "type": "downloadables", "description": f"Files: {name}"[:42],
            "properties": {"files": file_ids}, "metadata": metadata})
        product = self._req("POST", "/v1/products/", {
            "name": name, "description": description, "metadata": metadata,
            "prices": [{"amount_type": "fixed", "price_amount": price_cents, "price_currency": "usd"}]})
        self._req("POST", f"/v1/products/{product['id']}/benefits", {"benefits": [benefit["id"]]})
        link = self._req("POST", "/v1/checkout-links/", {
            "payment_processor": "stripe", "products": [product["id"]], "metadata": metadata})
        return {"product_id": product["id"], "checkout_url": link["url"], "benefit_id": benefit["id"]}

    def get_order(self, order_id: str) -> dict[str, Any]:
        return self._req("GET", f"/v1/orders/{order_id}")


# ---------------------------------------------------------------- webhooks
def _usd(cents: int | Decimal) -> Decimal:
    return (Decimal(cents) / 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def email_hash(email: str) -> str:
    return hashlib.sha256(email.strip().lower().encode()).hexdigest()


class PolarWebhooks:
    """Books Polar orders. All writes run as the platform's system principal in one transaction."""

    HANDLED = {"order.paid", "order.refunded"}

    def __init__(self, db, client: PolarClient | None, *, environment: str = "sandbox",
                 notify: Callable[[str, str], None] | None = None, test_product_ids: frozenset[str] = frozenset()):
        self.db, self.client, self.environment, self.notify = db, client, environment, notify
        # The owner's own hidden test products: their orders prove the payment path end to end
        # (signature, delivery, API read-back) but are never booked as anyone's revenue.
        self.test_product_ids = test_product_ids
        self._system = db.system_principal()

    def handle(self, event_id: str, event: dict[str, Any]) -> dict[str, Any]:
        etype = event.get("type") or "unknown"
        data = event.get("data") or {}
        try:
            with self.db.session(self._system) as c:
                if c.execute("select 1 from webhook_events where provider='polar' and event_id=%s",
                             (event_id,)).fetchone():
                    return {"outcome": "duplicate_event"}
                product_id = data.get("product_id") or (data.get("product") or {}).get("id")
                if etype.startswith("order.") and product_id in self.test_product_ids:
                    outcome, detail, challenge = self._test_order(c, etype, data, product_id)
                elif etype == "order.paid":
                    outcome, detail, challenge = self._order_paid(c, data)
                elif etype in ("order.refunded", "order.updated") and data.get("refunded_amount"):
                    outcome, detail, challenge = self._order_refunded(c, data)
                elif etype.startswith("dispute."):
                    outcome, detail, challenge = "needs_owner_review", {"status": data.get("status")}, None
                else:
                    outcome, detail, challenge = "ignored", {}, None
                c.execute("insert into webhook_events(provider,event_id,event_type,object_id,outcome,detail) "
                          "values ('polar',%s,%s,%s,%s,%s::jsonb)",
                          (event_id, etype, data.get("id") or data.get("order_id"), outcome, json.dumps(detail, default=str)))
        except psycopg.errors.UniqueViolation:
            return {"outcome": "duplicate_event"}
        if self.notify and challenge and outcome in ("verified", "collected_unverified", "refund_recorded",
                                                     "blocked_owner_client", "test_order_confirmed",
                                                     "test_order_unconfirmed"):
            try:
                self.notify(challenge, self._owner_text(outcome, detail))
            except Exception:  # noqa: BLE001 - a failed notice must not fail the booking
                log.exception("owner notice for Polar event %s failed", event_id)
        return {"outcome": outcome, **{k: v for k, v in detail.items() if k in ("sale_id", "agent_code")}}

    # ------------------------------------------------------------ order.paid
    def _order_paid(self, c, o: dict[str, Any]):
        order_id = o.get("id")
        product_id = o.get("product_id") or (o.get("product") or {}).get("id")
        prod = c.execute("select p.*, a.code as agent_code, a.challenge_id from agent_products p "
                         "join agents a on a.id=p.agent_id where p.provider='polar' and p.provider_product_id=%s",
                         (product_id,)).fetchone()
        if prod is None:
            # Not an agent's product (e.g. the owner's own hidden test product): confirm it was
            # really paid, tell the owner, and book nothing.
            return self._test_order(c, "order.paid", o, product_id)
        base = {"order_id": order_id, "product_id": product_id, "agent_code": prod["agent_code"],
                "product_name": prod["name"]}
        if (o.get("currency") or "").lower() != "usd":
            return "unsupported_currency", {**base, "currency": o.get("currency")}, prod["challenge_id"]
        net = int(o.get("net_amount") or 0)
        if net <= 0:
            return "zero_amount", base, None
        if c.execute("select 1 from sales where payment_provider='polar' and provider_payment_id=%s",
                     (order_id,)).fetchone():
            return "duplicate_sale", base, None

        email = ((o.get("customer") or {}).get("email") or "").strip()
        country = (((o.get("customer") or {}).get("billing_address") or o.get("billing_address") or {})
                   .get("country") or None)
        if not email:
            return "missing_customer", base, prod["challenge_id"]
        h = email_hash(email)
        cust = c.execute("select id from customers where agent_id=%s and contact_email_hash=%s order by created_at limit 1",
                         (prod["agent_id"], h)).fetchone()
        if cust is None:
            blocked = c.execute("select owner_contact_blocked(%s, array[%s], array[]::text[], array[]::text[]) as b",
                                (prod["agent_id"], email)).fetchone()["b"]
            if blocked:
                return "blocked_owner_client", base, prod["challenge_id"]
            tax_id = (o.get("customer") or {}).get("tax_id")
            cust = c.execute("insert into customers(agent_id,workspace_id,display_name,segment,country,contact_email_hash,"
                             "acquisition_channel) values (%s,%s,%s,%s,%s,%s,'polar') returning id",
                             (prod["agent_id"], prod["workspace_id"], f"Polar customer {h[:8]}",
                              "b2b" if tax_id else "b2c", country[:2].upper() if country else None, h)).fetchone()

        fee_cents, fee_estimated = o.get("platform_fee_amount"), False
        if fee_cents is None or (o.get("platform_fee_currency") or "usd").lower() != "usd":
            fee_cents = int(Decimal(net) * EST_FEE_RATE) + EST_FEE_FIXED_CENTS
            fee_estimated = True
        gross, fee = _usd(net), min(_usd(int(fee_cents)), _usd(net))
        sale = c.execute("insert into sales(agent_id,workspace_id,project_id,customer_id,description,currency,"
                         "amount_original,fx_rate_to_usd,gross_amount_usd,status) "
                         "values (%s,%s,%s,%s,%s,'USD',%s,1,%s,'pending') returning id",
                         (prod["agent_id"], prod["workspace_id"], prod["project_id"], cust["id"],
                          f"Polar order: {prod['name']}"[:300], gross, gross)).fetchone()["id"]
        c.execute("select record_payment_collection(%s,'polar',%s,%s,%s,coalesce(%s::timestamptz, now()))",
                  (sale, order_id, gross, fee, o.get("created_at")))

        confirmed, why = self._confirm(o, product_id, net)
        detail = {**base, "sale_id": str(sale), "gross_usd": str(gross), "fee_usd": str(fee),
                  "fee_estimated": fee_estimated, "api_confirmed": confirmed}
        if not confirmed:
            return "collected_unverified", {**detail, "reason": why}, prod["challenge_id"]
        evidence = {"provider": "polar", "environment": self.environment, "order_id": order_id,
                    "product_id": product_id, "net_amount_cents": net, "fee_cents": int(fee_cents),
                    "fee_estimated": fee_estimated, "api_confirmed": True, "webhook_signature": "verified"}
        c.execute("select verify_sale(%s,%s::jsonb)", (sale, json.dumps(evidence)))
        return "verified", detail, prod["challenge_id"]

    def _confirm(self, o: dict[str, Any], product_id: str, net: int) -> tuple[bool, str]:
        """Read the order back from Polar with our own token, so a leaked webhook secret alone
        cannot create verified revenue."""
        if self.client is None:
            return False, "no Polar API token configured"
        try:
            real = self.client.get_order(o["id"])
        except (PolarError, httpx.HTTPError) as e:
            return False, f"order read-back failed: {str(e)[:200]}"
        if not (real.get("paid") or real.get("status") == "paid"):
            return False, "Polar does not report the order as paid"
        if (real.get("product_id") or (real.get("product") or {}).get("id")) != product_id:
            return False, "product does not match"
        if int(real.get("net_amount") or 0) != net:
            return False, "amount does not match"
        return True, ""

    # ------------------------------------------------------------ owner test orders
    def _test_order(self, c, etype: str, o: dict[str, Any], product_id: str):
        challenge = c.execute("select id from challenges order by created_at limit 1").fetchone()
        base = {"order_id": o.get("id"), "product_id": product_id, "net_amount_cents": o.get("net_amount"),
                "event_type": etype}
        if etype != "order.paid":
            return "test_order_event", base, None
        confirmed, why = self._confirm(o, product_id, int(o.get("net_amount") or 0))
        if confirmed:
            return "test_order_confirmed", base, challenge["id"] if challenge else None
        return "test_order_unconfirmed", {**base, "reason": why}, challenge["id"] if challenge else None

    # ------------------------------------------------------------ refunds
    def _order_refunded(self, c, o: dict[str, Any]):
        order_id = o.get("id")
        s = c.execute("select s.*, a.code as agent_code, a.challenge_id from sales s join agents a on a.id=s.agent_id "
                      "where s.payment_provider='polar' and s.provider_payment_id=%s", (order_id,)).fetchone()
        if s is None:
            return "unknown_order", {"order_id": order_id}, None
        base = {"order_id": order_id, "sale_id": str(s["id"]), "agent_code": s["agent_code"]}
        if s["status"] not in ("collected", "partially_refunded", "disputed"):
            return "ignored", {**base, "sale_status": s["status"]}, None
        total_cents = int(o.get("refunded_amount") or 0)
        already = c.execute("select coalesce(sum(amount_usd),0) as v from refunds where sale_id=%s", (s["id"],)).fetchone()["v"]
        delta = min(_usd(total_cents), Decimal(s["gross_amount_usd"])) - Decimal(already)
        if delta <= 0:
            return "refund_already_recorded", base, None
        c.execute("select record_refund(%s,%s,%s,%s)",
                  (s["id"], delta, "Polar refund", f"polar:{order_id}:{total_cents}"))
        return "refund_recorded", {**base, "refund_usd": str(delta)}, s["challenge_id"]

    @staticmethod
    def _owner_text(outcome: str, d: dict[str, Any]) -> str:
        agent, product = d.get("agent_code", "?"), d.get("product_name", "")
        if outcome == "verified":
            return (f"💰 بيع جديد موثّق للوكيل {agent}: {product}\n"
                    f"المبلغ {d.get('gross_usd')} دولار، الرسوم {d.get('fee_usd')} دولار. سُجّل في دفتر الأرباح تلقائياً.")
        if outcome == "collected_unverified":
            return (f"💰 بيع جديد للوكيل {agent}: {product} بمبلغ {d.get('gross_usd')} دولار.\n"
                    f"لم يُوثَّق تلقائياً ({d.get('reason')}). راجعه في لوحة التحكم ووثّقه أو ارفضه.")
        if outcome == "test_order_confirmed":
            return ("✅ وصل شراؤك التجريبي من Polar إلى المنصة، وتأكد من Polar نفسه أنه مدفوع. لم يُحسب ربحاً لأي وكيل. "
                    "يمكنك الآن استرداد المبلغ من لوحة Polar.")
        if outcome == "test_order_unconfirmed":
            return (f"⚠️ وصل شراؤك التجريبي إلى المنصة لكن تعذّر تأكيده من Polar ({d.get('reason')}). "
                    "لم يُسجَّل شيء.")
        if outcome == "refund_recorded":
            return f"↩️ استرداد {d.get('refund_usd')} دولار على بيع للوكيل {agent}. خُصم من أرباحه."
        return (f"⚠️ عميل محمي اشترى منتجاً للوكيل {agent} ({product}). لم يُسجَّل كبيع. "
                f"قرّر في Polar إن كنت تريد إعادة المبلغ.")
