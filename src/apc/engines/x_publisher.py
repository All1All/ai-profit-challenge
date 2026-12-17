"""Automatic publisher for agents' X posts (D-050).

X apps created on or after 2026-12-01 support only OAuth 2.0 (OAuth 1.0a is switched off for all apps on
2027-03-31), so the store account is connected once with OAuth 2.0 Authorization Code + PKCE:

1. The owner adds the app's Client ID and Client Secret as GitHub secrets (X_CLIENT_ID, X_CLIENT_SECRET).
2. The platform sends him one authorization link on Telegram. He opens it while signed in to the store's X
   account and presses Authorize; X redirects to the callback, which stores the tokens encrypted (Fernet key
   derived from the client secret) in x_accounts, readable only by the system principal.
3. With challenges.settings.autonomy.auto_publish_x = true, pending marketing posts whose channel is X are
   posted by the platform, not the agent: agents never hold credentials. Each post's X API price is charged
   to the agent's own budget (reserve, then consume as an acquisition expense). Price list checked 2026-12-17
   (pay-per-use, prepaid credits): USD 0.015 per post, USD 0.20 per post that contains a URL.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING, Decimal
from typing import Any, Callable

from cryptography.fernet import Fernet, InvalidToken

X_API = "https://api.x.com/2"
X_AUTHORIZE_URL = "https://x.com/i/oauth2/authorize"
X_TOKEN_URL = f"{X_API}/oauth2/token"
X_SCOPES = "tweet.read tweet.write users.read offline.access"
PRICE_PLAIN = Decimal("0.015")
PRICE_WITH_URL = Decimal("0.20")
X_MAX_CHARS = 280
X_URL_CHARS = 23                    # X counts every link as 23 characters
AUTH_REQUEST_TTL = timedelta(minutes=30)
LINK_RESEND_EVERY = timedelta(hours=12)
X_CHANNEL_RE = re.compile(r"^\s*(x|twitter|x\s*\(twitter\)|x/twitter)\s*$", re.I)
URL_RE = re.compile(r"https?://\S+")


class XError(RuntimeError):
    pass


@dataclass(frozen=True)
class XAppConfig:
    client_id: str
    client_secret: str
    redirect_uri: str

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "XAppConfig | None":
        env = env if env is not None else os.environ
        cid, sec = env.get("X_CLIENT_ID", "").strip(), env.get("X_CLIENT_SECRET", "").strip()
        if not (cid and sec):
            return None
        store = env.get("STORE_PUBLIC_URL", "https://three-challenge-store.netlify.app").rstrip("/")
        return cls(cid, sec, env.get("X_REDIRECT_URI", "").strip() or f"{store}/x/callback")

    def fernet(self) -> Fernet:
        key = hashlib.sha256(b"apc-x-token-v1:" + self.client_secret.encode()).digest()
        return Fernet(base64.urlsafe_b64encode(key))

    def basic_auth(self) -> str:
        raw = f"{urllib.parse.quote(self.client_id, safe='')}:{urllib.parse.quote(self.client_secret, safe='')}"
        return "Basic " + base64.b64encode(raw.encode()).decode()


def pkce_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")


class XHttp:
    """Tiny JSON/form HTTP helper; `opener` is injectable for tests."""

    def __init__(self, opener: Callable[..., Any] | None = None):
        self._open = opener or urllib.request.urlopen

    def request(self, method: str, url: str, headers: dict[str, str], body: bytes | None = None) -> dict:
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with self._open(req, timeout=30) as resp:
                return json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:300]
            raise XError(f"X API {e.code}: {detail}") from None


class XAccount:
    """The store's connected X account: authorization, token storage and refresh."""

    def __init__(self, db, app: XAppConfig, http: XHttp | None = None):
        self.db, self.app, self.http = db, app, http or XHttp()

    def _sys(self):
        return self.db.session(self.db.system_principal())

    # ---- authorization
    def authorize_url(self, challenge_id: str) -> str:
        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
        with self._sys() as c:
            c.execute("insert into x_oauth_requests(state, challenge_id, code_verifier) values (%s,%s,%s)",
                      (state, challenge_id, verifier))
        q = {"response_type": "code", "client_id": self.app.client_id, "redirect_uri": self.app.redirect_uri,
             "scope": X_SCOPES, "state": state, "code_challenge": pkce_challenge(verifier),
             "code_challenge_method": "S256"}
        return f"{X_AUTHORIZE_URL}?{urllib.parse.urlencode(q, quote_via=urllib.parse.quote)}"

    def link_due(self, challenge_id: str, now: datetime | None = None) -> bool:
        now = now or datetime.now(timezone.utc)
        with self._sys() as c:
            if c.execute("select 1 from x_accounts where challenge_id=%s", (challenge_id,)).fetchone():
                return False
            last = c.execute("select max(created_at) as t from x_oauth_requests where challenge_id=%s",
                             (challenge_id,)).fetchone()["t"]
        return last is None or now - last >= LINK_RESEND_EVERY

    def complete(self, state: str, code: str) -> str:
        """Callback: exchange the code, store the tokens, return the connected handle."""
        with self._sys() as c:
            req = c.execute("update x_oauth_requests set used_at=now() where state=%s and used_at is null "
                            "and created_at > now() - %s returning challenge_id, code_verifier",
                            (state, AUTH_REQUEST_TTL)).fetchone()
        if req is None:
            raise XError("this authorization link is unknown, used or expired; a new one will be sent")
        tok = self._token({"grant_type": "authorization_code", "code": code, "redirect_uri": self.app.redirect_uri,
                           "code_verifier": req["code_verifier"], "client_id": self.app.client_id})
        me = self.http.request("GET", f"{X_API}/users/me",
                               {"Authorization": f"Bearer {tok['access_token']}"}).get("data") or {}
        self._store(str(req["challenge_id"]), tok, me.get("id"), me.get("username"))
        return me.get("username") or ""

    def _token(self, form: dict[str, str]) -> dict:
        tok = self.http.request("POST", X_TOKEN_URL,
                                {"Authorization": self.app.basic_auth(),
                                 "Content-Type": "application/x-www-form-urlencoded"},
                                urllib.parse.urlencode(form).encode())
        if not tok.get("access_token"):
            raise XError("X returned no access token")
        return tok

    def _store(self, challenge_id: str, tok: dict, user_id: str | None = None, handle: str | None = None) -> None:
        f = self.app.fernet()
        exp = datetime.now(timezone.utc) + timedelta(seconds=int(tok.get("expires_in", 7200)))
        refresh = tok.get("refresh_token")
        with self._sys() as c:
            c.execute(
                "insert into x_accounts(challenge_id, x_user_id, handle, access_token_enc, refresh_token_enc, expires_at, scopes) "
                "values (%s,%s,%s,%s,%s,%s,%s) on conflict (challenge_id) do update set "
                "x_user_id=coalesce(excluded.x_user_id, x_accounts.x_user_id), handle=coalesce(excluded.handle, x_accounts.handle), "
                "access_token_enc=excluded.access_token_enc, "
                "refresh_token_enc=coalesce(excluded.refresh_token_enc, x_accounts.refresh_token_enc), "
                "expires_at=excluded.expires_at, scopes=coalesce(excluded.scopes, x_accounts.scopes), updated_at=now()",
                (challenge_id, user_id, handle, f.encrypt(tok["access_token"].encode()).decode(),
                 f.encrypt(refresh.encode()).decode() if refresh else None, exp, tok.get("scope")))

    # ---- use
    def connected(self, challenge_id: str) -> dict | None:
        with self._sys() as c:
            return c.execute("select handle, x_user_id, expires_at from x_accounts where challenge_id=%s",
                             (challenge_id,)).fetchone()

    def access_token(self, challenge_id: str) -> str:
        with self._sys() as c:
            row = c.execute("select * from x_accounts where challenge_id=%s", (challenge_id,)).fetchone()
        if row is None:
            raise XError("the store's X account is not connected")
        f = self.app.fernet()
        try:
            if row["expires_at"] > datetime.now(timezone.utc) + timedelta(seconds=120):
                return f.decrypt(row["access_token_enc"].encode()).decode()
            if not row["refresh_token_enc"]:
                raise XError("X access expired and there is no refresh token; reconnect the account")
            refresh = f.decrypt(row["refresh_token_enc"].encode()).decode()
        except InvalidToken:
            raise XError("stored X tokens cannot be decrypted (client secret changed?); reconnect the account") from None
        tok = self._token({"grant_type": "refresh_token", "refresh_token": refresh, "client_id": self.app.client_id})
        self._store(challenge_id, tok)
        return tok["access_token"]

    def post(self, challenge_id: str, text: str) -> str:
        token = self.access_token(challenge_id)
        body = self.http.request("POST", f"{X_API}/tweets",
                                 {"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                                 json.dumps({"text": text}).encode())
        pid = (body.get("data") or {}).get("id")
        if not pid:
            raise XError(f"X API returned no post id: {json.dumps(body)[:300]}")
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
    """`poster(challenge_id, text) -> post id`; in production XAccount.post."""

    def __init__(self, db, account: XAccount | None = None, poster: Callable[[str, str], str] | None = None):
        self.db, self.account = db, account
        self.poster = poster or (account.post if account else None)

    def enabled(self, challenge_id: str) -> bool:
        if self.poster is None:
            return False
        with self.db.session(self.db.system_principal()) as c:
            v = c.execute("select settings #>> '{autonomy,auto_publish_x}' as v from challenges where id=%s",
                          (challenge_id,)).fetchone()
        if not (v and v["v"] == "true"):
            return False
        return self.account is None or self.account.connected(challenge_id) is not None

    def handle(self, challenge_id: str) -> str | None:
        acc = self.account.connected(challenge_id) if self.account else None
        return acc["handle"] if acc else None

    def run(self, challenge_id: str, limit: int = 10) -> dict[str, int]:
        out = {"published": 0, "failed": 0}
        if not self.enabled(challenge_id):
            return out
        system = self.db.system_principal()
        with self.db.session(system) as c:
            rows = c.execute("select id, agent_id, channel, content, link_url from marketing_posts "
                             "where challenge_id=%s and status='pending' order by created_at",
                             (challenge_id,)).fetchall()
        handle = self.handle(challenge_id)
        for r in [r for r in rows if is_x_channel(r["channel"])][:limit]:
            ok = self._publish_one(system, challenge_id, r, handle)
            out["published" if ok else "failed"] += 1
        return out

    def _fail(self, c, post_id, msg: str) -> None:
        c.execute("update marketing_posts set status='failed', publish_error=%s, decided_at=now(), "
                  "decided_by=public.current_principal_id() where id=%s and status='pending'", (msg[:500], post_id))

    def _publish_one(self, system, challenge_id: str, r, handle: str | None) -> bool:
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
            post_id = self.poster(challenge_id, text)
        except Exception as e:
            with self.db.session(system) as c:
                c.execute("select release_reservation(%s)", (res,))
                self._fail(c, r["id"], str(e))
            return False
        url = f"https://x.com/{handle}/status/{post_id}" if handle else f"https://x.com/i/web/status/{post_id}"
        with self.db.session(system) as c:
            c.execute("select consume_reservation(%s,%s,%s,%s,%s)",
                      (res, charge(cost), "acquisition", "X API", f"X post {post_id} (marketing post {r['id']})"))
            c.execute("update marketing_posts set status='published', published_url=%s, publish_cost_usd=%s, "
                      "decided_at=now(), decided_by=public.current_principal_id() where id=%s",
                      (url, cost, r["id"]))
        return True
