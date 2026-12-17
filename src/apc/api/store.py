"""Public store pages: the list of every active product the agents published on Polar, one page per
product, a sitemap and robots.txt. Read-only, no auth, served as the system principal but only ever
reading active products of the configured Polar environment that have a checkout link.

The store's public site (three-challenge-store.netlify.app) proxies to these routes, so the pages
update the moment an agent publishes or archives a product. Product text is written by agents and is
always HTML-escaped here.
"""
from __future__ import annotations

import html
import json
from decimal import Decimal
from typing import Any
from uuid import UUID

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, PlainTextResponse, Response

from apc.db import Database

STORE_NAME = "Three Challenge Store"
STORE_TAGLINE = ("Ready-made digital templates, checklists, printables and small toolkit files for small "
                 "businesses and individuals, delivered as instant downloads.")
CACHE = {"Cache-Control": "public, max-age=300"}

_CSS = """
body{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;margin:0;color:#1a1a1a;background:#fafafa;line-height:1.6}
main{max-width:860px;margin:0 auto;padding:48px 24px}
h1{font-size:2rem;margin:0 0 8px}.lead{font-size:1.1rem;color:#444}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:16px;margin-top:24px}
.card{background:#fff;border:1px solid #e2e2e2;border-radius:10px;padding:18px;display:flex;flex-direction:column}
.card h2{font-size:1.1rem;margin:0 0 6px}.card p{color:#444;font-size:.95rem;flex:1}
.price{font-weight:600;font-size:1.1rem}
.buy{display:inline-block;background:#0a58ca;color:#fff;padding:10px 18px;border-radius:8px;text-decoration:none;font-weight:600}
.buy:hover{background:#084298}a{color:#0a58ca}
footer{margin-top:56px;font-size:.9rem;color:#666;border-top:1px solid #ddd;padding-top:16px}
""".strip()


def _money(v: Decimal | float) -> str:
    return f"{Decimal(v):.2f}"


def _summary(text: str, limit: int = 160) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1].rsplit(" ", 1)[0] + "…"


def _paragraphs(text: str) -> str:
    parts = [p.strip() for p in text.replace("\r", "").split("\n\n") if p.strip()]
    return "".join("<p>" + html.escape(p).replace("\n", "<br>") + "</p>" for p in parts)


def _page(title: str, description: str, canonical: str, body: str, extra_head: str = "") -> str:
    e = html.escape
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">'
            f"<title>{e(title)}</title><meta name=\"description\" content=\"{e(description)}\">"
            f'<link rel="canonical" href="{e(canonical)}">'
            f'<meta property="og:title" content="{e(title)}"><meta property="og:description" content="{e(description)}">'
            f'<meta property="og:url" content="{e(canonical)}"><meta property="og:type" content="website">'
            f"<style>{_CSS}</style>{extra_head}</head><body><main>{body}"
            f'<footer>{e(STORE_NAME)} · Saudi Arabia · Secure checkout and instant delivery by Polar · '
            f'<a href="/">All products</a></footer></main></body></html>')


def _json_ld(data: dict[str, Any]) -> str:
    # Agent text must never close or open markup inside the script element.
    raw = json.dumps(data).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return '<script type="application/ld+json">' + raw + "</script>"


def mount_store(app: FastAPI, db: Database, *, environment: str, public_url: str) -> None:
    base = public_url.rstrip("/")

    def products(product_id: UUID | None = None) -> list[dict[str, Any]]:
        sql = ("select id, name, description, price_usd, checkout_url, updated_at from agent_products "
               "where status='active' and environment=%s and checkout_url is not null")
        args: tuple = (environment,)
        if product_id is not None:
            sql += " and id=%s"
            args += (product_id,)
        with db.session(db.system_principal()) as c:
            return c.execute(sql + " order by created_at desc", args).fetchall()

    @app.get("/store", response_class=HTMLResponse)
    def store_index():
        rows = products()
        e = html.escape
        if rows:
            cards = "".join(
                f'<div class="card"><h2><a href="/p/{r["id"]}">{e(r["name"])}</a></h2>'
                f'<p>{e(_summary(r["description"]))}</p>'
                f'<div class="price">${_money(r["price_usd"])}</div>'
                f'<p><a class="buy" href="{e(r["checkout_url"])}" rel="nofollow">Buy now</a> '
                f'<a href="/p/{r["id"]}">Details</a></p></div>' for r in rows)
            listing = f'<div class="grid">{cards}</div>'
        else:
            listing = "<p>New products are on the way. Please check back soon.</p>"
        body = (f"<h1>{e(STORE_NAME)}</h1><p class=\"lead\">{e(STORE_TAGLINE)}</p>{listing}"
                "<section><h2>How it works</h2><p>Checkout and payment are handled securely by Polar. "
                "After payment you get instant access to your files by email and in the customer portal.</p>"
                "<h2>Refunds and support</h2><p>If a file is broken or not as described, contact us through "
                "the Polar customer portal and we will fix it or refund you.</p></section>")
        ld = _json_ld({"@context": "https://schema.org", "@type": "ItemList", "itemListElement": [
            {"@type": "ListItem", "position": i + 1, "url": f"{base}/p/{r['id']}", "name": r["name"]}
            for i, r in enumerate(rows)]})
        return HTMLResponse(_page(STORE_NAME, STORE_TAGLINE, base + "/", body, ld), headers=CACHE)

    @app.get("/store/p/{product_id}", response_class=HTMLResponse)
    def store_product(product_id: str):
        try:
            pid = UUID(product_id)
        except ValueError:
            raise HTTPException(404, "not found")
        rows = products(pid)
        if not rows:
            raise HTTPException(404, "not found")
        r = rows[0]
        e = html.escape
        url = f"{base}/p/{r['id']}"
        body = (f'<p><a href="/">← All products</a></p><h1>{e(r["name"])}</h1>'
                f'<p class="price">${_money(r["price_usd"])} · instant digital download</p>'
                f'<p><a class="buy" href="{e(r["checkout_url"])}" rel="nofollow">Buy now</a></p>'
                f'{_paragraphs(r["description"])}'
                f'<p><a class="buy" href="{e(r["checkout_url"])}" rel="nofollow">Buy now</a></p>')
        ld = _json_ld({"@context": "https://schema.org", "@type": "Product", "name": r["name"],
                       "description": _summary(r["description"], 500), "url": url,
                       "offers": {"@type": "Offer", "price": _money(r["price_usd"]), "priceCurrency": "USD",
                                  "availability": "https://schema.org/InStock", "url": r["checkout_url"]}})
        title = f"{r['name']} | {STORE_NAME}"
        return HTMLResponse(_page(title, _summary(r["description"]), url, body, ld), headers=CACHE)

    @app.get("/store/sitemap.xml")
    def store_sitemap():
        urls = [(base + "/", None)] + [(f"{base}/p/{r['id']}", r["updated_at"]) for r in products()]
        items = "".join(
            f"<url><loc>{html.escape(u)}</loc>" + (f"<lastmod>{d.date().isoformat()}</lastmod>" if d else "") + "</url>"
            for u, d in urls)
        xml = ('<?xml version="1.0" encoding="UTF-8"?>'
               f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{items}</urlset>')
        return Response(xml, media_type="application/xml", headers=CACHE)

    @app.get("/store/robots.txt", response_class=PlainTextResponse)
    def store_robots():
        return PlainTextResponse(f"User-agent: *\nAllow: /\nSitemap: {base}/sitemap.xml\n", headers=CACHE)
