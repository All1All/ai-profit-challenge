"""Automatic publisher for agents' X posts (D-050).

When the store's X account is connected (four OAuth 1.0a secrets) and the challenge has
settings.autonomy.auto_publish_x = true, pending marketing posts whose channel is X are posted to the store
account by the platform, not by the agent: agents never hold credentials. Each post's X API price is charged
to the agent's own budget (reserve, then consume as an acquisition expense). Price list checked 2026-12-17 on
docs.x.com (pay-per-use): USD 0.015 per post, USD 0.20 per post that contains a URL.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from typing import Any, Callable

X_POST_URL = "https://api.x.com/2/tweets"
PRICE_PLAIN = Decimal("0.015")
PRICE_WITH_URL = Decimal("0.20")
X_MAX_CHARS = 280
X_URL_CHARS = 23                    # X counts every link as 23 characters
X_CHANNEL_RE = re.compile(r"^\s*(x|twitter|x\s*\(twitter\)|x/twitter)\s*$", re.I)
URL_RE = re.compile(r"https?://\S+")


@dataclass(frozen=True)
class XCredentials:
    api_key: str
    api_secret: str
    access_token: str
    access_secret: str

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "XCredentials | None":
        env = env if env is not None else os.environ
        vals = [env.get(k, "").strip() for k in ("X_API_KEY", "X_API_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_TOKEN_SECRET")]
        return cls(*vals) if all(vals) else None


def _pct(s: str) -> str:
    return urllib.parse.quote(s, safe="~")


def oauth1_header(method: str, url: str, creds: XCredentials, nonce: str | None = None,
                  timestamp: str | None = None) -> str:
    """OAuth 1.0a HMAC-SHA1 Authorization header for a JSON-body request (body is not signed)."""
    params = {
        "oauth_consumer_key": creds.api_key,
        "oauth_nonce": nonce or secrets.token_hex(16),
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": timestamp or str(int(time.time())),
        "oauth_token": creds.access_token,
        "oauth_version": "1.0",
    }
    param_str = "&".join(f"{_pct(k)}={_pct(v)}" for k, v in sorted(params.items()))
    base = "&".join([method.upper(), _pct(url), _pct(param_str)])
    key = f"{_pct(creds.api_secret)}&{_pct(creds.access_secret)}"
    sig = base64.b64encode(hmac.new(key.encode(), base.encode(), hashlib.sha1).digest()).decode()
    params["oauth_signature"] = sig
    return "OAuth " + ", ".join(f'{_pct(k)}="{_pct(v)}"' for k, v in sorted(params.items()))


class XClient:
    def __init__(self, creds: XCredentials, opener: Callable[..., Any] | None = None):
        self.creds = creds
        self._open = opener or urllib.request.urlopen

    def post(self, text: str) -> str:
        """Create a post; returns its id. Raises RuntimeError with X's message on failure."""
        req = urllib.request.Request(X_POST_URL, data=json.dumps({"text": text}).encode(), method="POST",
                                     headers={"Authorization": oauth1_header("POST", X_POST_URL, self.creds),
                                              "Content-Type": "application/json"})
        try:
            with self._open(req, timeout=30) as resp:
                body = json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as e:   # type: ignore[attr-defined]
            detail = e.read().decode(errors="replace")[:300]
            raise RuntimeError(f"X API {e.code}: {detail}") from None
        pid = (body.get("data") or {}).get("id")
        if not pid:
            raise RuntimeError(f"X API returned no post id: {json.dumps(body)[:300]}")
        return str(pid)


def is_x_channel(channel: str) -> bool:
    return bool(X_CHANNEL_RE.match(channel or ""))


def compose(content: str, link_url: str | None) -> str:
    text = content.strip()
    if link_url and link_url not in text:
        text = f"{text}\n{link_url}"
    return text


def x_length(text: str) -> int:
    return len(URL_RE.sub("x" * X_URL_CHARS, text))


def price(text: str) -> Decimal:
    return PRICE_WITH_URL if URL_RE.search(text) else PRICE_PLAIN


def charge(cost: Decimal) -> Decimal:
    """The ledger keeps cents: round up (conservative accounting, D-014), so 0.015 is booked as 0.02."""
    return cost.quantize(Decimal("0.01"), rounding=ROUND_CEILING)


class XPublisher:
    def __init__(self, db, client: XClient | None, handle: str | None = None):
        self.db = db
        self.client = client
        self.handle = (handle or "").lstrip("@") or None

    def enabled(self, challenge_id: str) -> bool:
        if self.client is None:
            return False
        with self.db.session(self.db.system_principal()) as c:
            v = c.execute("select settings #>> '{autonomy,auto_publish_x}' as v from challenges where id=%s",
                          (challenge_id,)).fetchone()
        return bool(v) and v["v"] == "true"

    def run(self, challenge_id: str, limit: int = 10) -> dict[str, int]:
        out = {"published": 0, "failed": 0}
        if not self.enabled(challenge_id):
            return out
        system = self.db.system_principal()
        with self.db.session(system) as c:
            rows = c.execute("select id, agent_id, channel, content, link_url from marketing_posts "
                             "where challenge_id=%s and status='pending' order by created_at",
                             (challenge_id,)).fetchall()
        for r in [r for r in rows if is_x_channel(r["channel"])][:limit]:
            ok = self._publish_one(system, r)
            out["published" if ok else "failed"] += 1
        return out

    def _fail(self, c, post_id, msg: str) -> None:
        c.execute("update marketing_posts set status='failed', publish_error=%s, decided_at=now(), "
                  "decided_by=public.current_principal_id() where id=%s and status='pending'", (msg[:500], post_id))

    def _publish_one(self, system, r) -> bool:
        text = compose(r["content"], r["link_url"])
        if x_length(text) > X_MAX_CHARS:
            with self.db.session(system) as c:
                self._fail(c, r["id"], f"too long for X: {x_length(text)} > {X_MAX_CHARS} characters "
                                       f"(each link counts as {X_URL_CHARS})")
            return False
        cost = price(text)
        try:
            with self.db.session(system) as c:
                res = c.execute("select reserve_budget(%s,%s,%s) as r",
                                (r["agent_id"], charge(cost), f"X post {r['id']}")).fetchone()["r"]
        except Exception as e:   # insufficient budget, challenge not running
            with self.db.session(system) as c:
                self._fail(c, r["id"], f"budget: {e}".splitlines()[0])
            return False
        try:
            post_id = self.client.post(text)
        except Exception as e:
            with self.db.session(system) as c:
                c.execute("select release_reservation(%s)", (res,))
                self._fail(c, r["id"], str(e))
            return False
        url = (f"https://x.com/{self.handle}/status/{post_id}" if self.handle
               else f"https://x.com/i/web/status/{post_id}")
        with self.db.session(system) as c:
            c.execute("select consume_reservation(%s,%s,%s,%s,%s)",
                      (res, charge(cost), "acquisition", "X API", f"X post {post_id} (marketing post {r['id']})"))
            c.execute("update marketing_posts set status='published', published_url=%s, publish_cost_usd=%s, "
                      "decided_at=now(), decided_by=public.current_principal_id() where id=%s",
                      (url, cost, r["id"]))
        return True
