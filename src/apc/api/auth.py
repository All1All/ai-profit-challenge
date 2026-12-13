"""Dashboard sign-in: verify Supabase Auth access tokens and map them to principals.

Tokens are checked against the project's public JWKS (asymmetric signing keys), with issuer,
audience `authenticated` and expiry enforced. The auth user id (`sub`) is then resolved to an
active human principal by `principal_for_auth_user()`, which only the system principal may call.
"""
from __future__ import annotations

from typing import Callable
from uuid import UUID

import jwt

from apc.db import Database

ALGORITHMS = ["ES256", "RS256", "EdDSA"]


class SupabaseAuth:
    def __init__(self, db: Database, issuer: str, key_for_token: Callable[[str], object]):
        self.db = db
        self.issuer = issuer.rstrip("/")
        self._key_for_token = key_for_token

    @classmethod
    def for_project(cls, db: Database, project_url: str) -> "SupabaseAuth":
        base = project_url.rstrip("/")
        client = jwt.PyJWKClient(f"{base}/auth/v1/.well-known/jwks.json", cache_keys=True, lifespan=600)
        return cls(db, f"{base}/auth/v1", lambda tok: client.get_signing_key_from_jwt(tok).key)

    def auth_user_for(self, token: str) -> UUID | None:
        try:
            key = self._key_for_token(token)
            claims = jwt.decode(token, key, algorithms=ALGORITHMS, audience="authenticated", issuer=self.issuer,
                                options={"require": ["exp", "sub", "iss", "aud"]})
            if claims.get("role") != "authenticated":
                return None
            return UUID(claims["sub"])
        except (jwt.PyJWTError, ValueError, KeyError):
            return None

    def principal_for(self, token: str) -> str | None:
        user = self.auth_user_for(token)
        if user is None:
            return None
        with self.db.session(self.db.system_principal()) as c:
            row = c.execute("select principal_for_auth_user(%s) as id", (str(user),)).fetchone()
        return str(row["id"]) if row and row["id"] else None
