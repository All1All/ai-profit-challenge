"""Control API: the only path from people (dashboard, Telegram) to the database.

Every request runs in a database session as the caller's principal, so Row Level Security and
the owner/financial-controller checks inside the SQL functions apply. The API holds no business
rules of its own beyond input validation.

Auth: a Supabase Auth access token from the dashboard (verified against the project JWKS and
mapped to a human principal), or a per-person API token (sha256 hashes in APC_API_TOKENS) for
scripts.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from typing import Any, Literal
from uuid import UUID

import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, Field

from apc.api.auth import SupabaseAuth
from apc.db import Database
from apc.notify.telegram import ApprovalBot
from apc.payments.polar import PolarWebhooks, verify_signature


class TokenAuth:
    """Maps sha256(token) -> principal id. Tokens themselves are never stored."""

    def __init__(self, hashed: dict[str, str]):
        self.hashed = {k.lower(): v for k, v in hashed.items()}

    @classmethod
    def from_env(cls, value: str | None = None) -> "TokenAuth":
        # Format: "<sha256 hex>:<principal uuid>,<sha256 hex>:<principal uuid>"
        raw = value if value is not None else os.environ.get("APC_API_TOKENS", "")
        pairs = [p.split(":", 1) for p in raw.split(",") if ":" in p]
        return cls({h.strip(): pid.strip() for h, pid in pairs})

    def principal_for(self, token: str) -> str | None:
        digest = hashlib.sha256(token.encode()).hexdigest()
        for h, pid in self.hashed.items():
            if hmac.compare_digest(h, digest):
                return pid
        return None


class Decision(BaseModel):
    decision: Literal["approved", "rejected", "needs_info"]
    note: str | None = Field(default=None, max_length=2000)


class SaleVerification(BaseModel):
    evidence: dict[str, Any] = Field(min_length=1)


class SaleRejection(BaseModel):
    reason: str = Field(min_length=5, max_length=2000)


def _db_error(e: psycopg.Error) -> HTTPException:
    msg = getattr(e.diag, "message_primary", None) or "database error"
    if isinstance(e, psycopg.errors.InsufficientPrivilege):
        return HTTPException(403, msg)
    if isinstance(e, psycopg.errors.NoDataFound):
        return HTTPException(404, msg)
    if isinstance(e, (psycopg.errors.CheckViolation, psycopg.errors.RaiseException)):
        return HTTPException(409, msg)
    return HTTPException(400, msg)


def create_app(db: Database, auth: TokenAuth, bot: ApprovalBot | None = None,
               supabase_auth: SupabaseAuth | None = None, cors_origins: list[str] | None = None,
               polar: PolarWebhooks | None = None, polar_webhook_secret: str | None = None) -> FastAPI:
    app = FastAPI(title="AI Profit Challenge Control API", version="0.6.0")
    if cors_origins:
        from fastapi.middleware.cors import CORSMiddleware
        app.add_middleware(CORSMiddleware, allow_origins=cors_origins, allow_methods=["GET", "POST"],
                           allow_headers=["Authorization", "Content-Type"], allow_credentials=False)

    def principal(authorization: str | None = Header(default=None)) -> str:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(401, "missing bearer token")
        token = authorization.removeprefix("Bearer ").strip()
        pid = auth.principal_for(token)
        if pid is None and supabase_auth is not None and token.count(".") == 2:
            pid = supabase_auth.principal_for(token)
        if pid is None:
            raise HTTPException(401, "invalid token")
        return pid

    def run(pid: str, sql: str, args: tuple = (), *, many: bool = True):
        try:
            with db.session(UUID(pid)) as c:
                cur = c.execute(sql, args)
                return cur.fetchall() if many else cur.fetchone()
        except psycopg.Error as e:
            raise _db_error(e) from e

    @app.get("/health")
    def health() -> dict[str, str]:
        db.ping()
        return {"status": "ok"}

    @app.get("/v1/me")
    def me(pid: str = Depends(principal)):
        row = run(pid, "select p.id, p.display_name, array_agg(r.role_code order by r.role_code) as roles "
                       "from principals p join principal_roles r on r.principal_id=p.id and r.revoked_at is null "
                       "where p.id=%s group by p.id, p.display_name", (pid,), many=False)
        return row or {"id": pid, "roles": []}

    @app.get("/v1/overview")
    def overview(pid: str = Depends(principal)):
        agents = run(pid, "select f.*, a.code, a.name, a.status from agent_financial_summary f "
                          "join agents a on a.id=f.agent_id order by a.code")
        latest = run(pid, "select distinct on (agent_id) agent_id, rank, total_points, period_end from evaluations "
                          "order by agent_id, period_end desc, version desc")
        pending = run(pid, "select count(*) as n from approval_requests where status='pending'", many=False)
        return {"agents": agents, "latest_scores": latest, "pending_approvals": pending["n"]}

    @app.get("/v1/approvals")
    def approvals(status: Literal["pending", "approved", "rejected", "needs_info", "expired", "cancelled"] = "pending",
                  pid: str = Depends(principal)):
        return run(pid, "select r.*, a.code as agent_code from approval_requests r join agents a on a.id=r.agent_id "
                        "where r.status=%s order by r.created_at desc limit 200", (status,))

    @app.post("/v1/approvals/{request_id}/decision")
    def decide(request_id: UUID, body: Decision, pid: str = Depends(principal)):
        run(pid, "select decide_approval(%s,%s,'dashboard',%s)", (str(request_id), body.decision, body.note), many=False)
        return {"id": str(request_id), "status": body.decision}

    @app.get("/v1/sales/unverified")
    def unverified_sales(pid: str = Depends(principal)):
        return run(pid, "select s.*, a.code as agent_code from sales s join agents a on a.id=s.agent_id "
                        "where s.verification_status='unverified' and s.status='collected' order by s.collected_at")

    @app.post("/v1/sales/{sale_id}/verify")
    def verify_sale(sale_id: UUID, body: SaleVerification, pid: str = Depends(principal)):
        run(pid, "select verify_sale(%s,%s::jsonb)", (str(sale_id), json.dumps(body.evidence)), many=False)
        return {"id": str(sale_id), "verification_status": "verified"}

    @app.post("/v1/sales/{sale_id}/reject")
    def reject_sale(sale_id: UUID, body: SaleRejection, pid: str = Depends(principal)):
        run(pid, "select reject_sale(%s,%s)", (str(sale_id), body.reason), many=False)
        return {"id": str(sale_id), "verification_status": "rejected"}

    @app.get("/v1/reports")
    def reports(pid: str = Depends(principal)):
        return run(pid, "select id, report_type, title, period_end, created_at from reports order by created_at desc limit 60")

    @app.get("/v1/reports/{report_id}")
    def report(report_id: UUID, pid: str = Depends(principal)):
        row = run(pid, "select * from reports where id=%s", (str(report_id),), many=False)
        if row is None:
            raise HTTPException(404, "not found")
        return row

    @app.post("/telegram/webhook")
    async def telegram_webhook(request: Request,
                               x_telegram_bot_api_secret_token: str | None = Header(default=None)):
        if bot is None or not bot.verify_secret(x_telegram_bot_api_secret_token):
            raise HTTPException(403, "forbidden")
        return bot.handle_update(await request.json())

    @app.post("/webhooks/polar", status_code=202)
    async def polar_webhook(request: Request):
        body = await request.body()
        if polar is None or not polar_webhook_secret or not verify_signature(body, dict(request.headers),
                                                                             polar_webhook_secret):
            raise HTTPException(403, "forbidden")
        try:
            event = json.loads(body)
        except ValueError as e:
            raise HTTPException(400, "invalid json") from e
        # Errors propagate as 500 so Polar retries; bookings are idempotent per order and event id.
        return polar.handle(request.headers["webhook-id"], event)

    return app
