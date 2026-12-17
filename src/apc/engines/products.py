"""Agent tools for selling digital products through Polar (D-046; D-049 lifted the owner-line limits).

publish_product runs in the platform worker, not in the agent's container: it reads the files
the agent made in /workspace, creates the product in the owner's Polar account with the
platform's token (the agent never sees it), and registers the product as the agent's own so
paid orders are booked to it. Listings pass the product policy screen and the owner-service
check first; price and count are capped.
"""
from __future__ import annotations

import mimetypes
from typing import Callable
from uuid import UUID

import psycopg

from apc.engines.market_guard import REFUSAL, off_market
from apc.engines.product_policy import (MAX_ACTIVE_PRODUCTS, MAX_FILE_BYTES, MAX_FILES, MAX_PRICE_USD,
                                        MIN_PRICE_USD, file_violation, policy_violation)
from apc.payments.polar import PolarClient, PolarError, UploadFile
from apc.tools.base import ToolContext, ToolResult, ToolSpec, schema
from apc.tools.builtin import NS, S, _json, _rows

MAX_NAME = 64
NOT_CONNECTED = ("Polar is not connected yet: the owner is opening the account. Keep preparing the product files, "
                 "listing text and price now, save them with remember, and publish when you are told Polar is ready.")


def _publish(client_factory: Callable[[], PolarClient | None]):
    def publish_product(ctx: ToolContext, a: dict) -> ToolResult:
        name, desc, price = a["name"].strip(), a["description"].strip(), float(a["price_usd"])
        # Agents often pass "/workspace/..." (what they see in the container); accept it.
        a = {**a, "file_paths": [p.strip().removeprefix("/workspace/") for p in a["file_paths"]]}
        try:
            project_id = str(UUID(a["project_id"])) if a.get("project_id") else None
        except ValueError:
            return ToolResult("project_id must be the full project UUID (or null).", is_error=True)
        if not 3 <= len(name) <= MAX_NAME:
            return ToolResult(f"Name must be 3-{MAX_NAME} characters.", is_error=True)
        why = policy_violation(name, desc, *a["file_paths"])
        if why:
            return ToolResult(why, is_error=True)
        if off_market(name, desc):
            return ToolResult(REFUSAL, is_error=True)
        if not MIN_PRICE_USD <= price <= MAX_PRICE_USD:
            return ToolResult(f"Price must be between {MIN_PRICE_USD} and {MAX_PRICE_USD} USD.", is_error=True)
        if len(desc) < 20:
            return ToolResult("Description is too short: say what the buyer downloads and who it is for.", is_error=True)
        for p in a["file_paths"]:
            if (bad := file_violation(p)):
                return ToolResult(bad, is_error=True)
        active = _rows(ctx, "select count(*) as n from agent_products where agent_id=%s and status='active'",
                       (str(ctx.agent_id),))[0]["n"]
        if active >= MAX_ACTIVE_PRODUCTS:
            return ToolResult(f"You already have {active} active products (limit {MAX_ACTIVE_PRODUCTS}). "
                              "Improve or promote the ones you have.", is_error=True)
        client = client_factory()
        if client is None:
            return ToolResult(NOT_CONNECTED, is_error=True)
        reader = getattr(ctx.sandbox, "read_file", None)
        if reader is None:
            return ToolResult("No workspace is attached, so there are no files to publish.", is_error=True)
        files = []
        for p in a["file_paths"]:
            try:
                data = reader(p, max_bytes=MAX_FILE_BYTES)
            except (FileNotFoundError, ValueError) as e:
                return ToolResult(f"Cannot read {p}: {e}", is_error=True)
            if not data:
                return ToolResult(f"{p} is empty.", is_error=True)
            files.append(UploadFile(p.rsplit("/", 1)[-1], mimetypes.guess_type(p)[0] or "application/octet-stream", data))

        with ctx.db.session(ctx.principal_id) as c:
            code = c.execute("select code from agents where id=%s", (str(ctx.agent_id),)).fetchone()["code"]
        meta = {"apc_agent_id": str(ctx.agent_id), "apc_agent_code": code}
        try:
            res = client.publish_digital_product(name=name, description=desc, price_cents=round(price * 100),
                                                 files=files, metadata=meta)
        except PolarError as e:
            return ToolResult(f"Polar refused the product: {e}", is_error=True)
        try:
            with ctx.db.session(ctx.db.system_principal()) as c:
                row = c.execute(
                    "insert into agent_products(agent_id,workspace_id,project_id,environment,provider_product_id,"
                    "checkout_url,name,description,price_usd,file_names) values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                    "returning id", (str(ctx.agent_id), str(ctx.workspace_id), project_id, client.environment,
                                     res["product_id"], res["checkout_url"], name, desc, price,
                                     [f.name for f in files])).fetchone()
        except psycopg.errors.CheckViolation as e:
            return ToolResult(f"Refused: {e.diag.message_primary}. The product exists in Polar but is not "
                              "registered; tell the owner so he archives it.", is_error=True)
        return ToolResult(_json({"product_id": str(row["id"]), "checkout_url": res["checkout_url"],
                                 "environment": client.environment, "price_usd": price}))
    return publish_product


def list_my_products(ctx: ToolContext, a: dict) -> ToolResult:
    rows = _rows(ctx, "select p.id, p.name, p.price_usd, p.checkout_url, p.status, p.environment, p.created_at, "
                      "(select count(*) from sales s where s.agent_id=p.agent_id and s.payment_provider='polar' "
                      " and s.verification_status='verified' "
                      " and s.verification_evidence->>'product_id' = p.provider_product_id) as verified_sales "
                      "from agent_products p where p.agent_id=%s order by p.created_at desc",
                 (str(ctx.agent_id),))
    return ToolResult(_json(rows))


def product_tools(client_factory: Callable[[], PolarClient | None] = PolarClient.from_env) -> list[ToolSpec]:
    return [
        ToolSpec("publish_product",
                 "Publish a ready-made digital product (files you made in /workspace) for sale on Polar, the store's ready "
                 "checkout. Returns a checkout link; it also appears on the public store page automatically. Polar allows "
                 "templates, toolkits, checklists, worksheets, printables, spreadsheets, code, design and audio assets. "
                 "Polar refuses services or custom work, resume/CV/hiring/exam-prep products, eBooks and physical goods "
                 "(use another channel for those). "
                 f"Price {MIN_PRICE_USD}-{MAX_PRICE_USD} USD, up to {MAX_FILES} files. "
                 "file_paths are paths inside /workspace made with sandbox_exec, e.g. 'out/kit.zip'.",
                 schema({"name": {"type": "string", "maxLength": MAX_NAME}, "description": S,
                         "price_usd": {"type": "number", "minimum": MIN_PRICE_USD, "maximum": MAX_PRICE_USD},
                         "file_paths": {"type": "array", "items": S, "minItems": 1, "maxItems": MAX_FILES},
                         "project_id": {"type": ["string", "null"],
                                        "description": "Full project UUID from create_project, or null"}}),
                 _publish(client_factory), risk_level=2, rate_limit_per_hour=6),
        ToolSpec("list_my_products", "Your published products with checkout links and verified sales counts.",
                 schema({}), list_my_products),
    ]

