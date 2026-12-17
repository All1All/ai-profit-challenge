"""Public store pages (owner approval 2026-12-17: auto-updating store page listing every published product)."""
from __future__ import annotations

from fastapi.testclient import TestClient

from apc.api.app import TokenAuth, create_app
from apc.api.store import mount_store

BASE = "https://store.example"


def _client(database, environment="production"):
    app = create_app(database, TokenAuth({}))
    mount_store(app, database, environment=environment, public_url=BASE + "/")
    return TestClient(app)


def _add(database, code, pid, name, *, env="production", status="active", checkout="https://buy.polar.sh/x",
         description="Printable trackers for family caregivers.\n\nIncludes <b>10</b> pages."):
    with database.admin() as c:
        a = c.execute("select id, workspace_id from agents where code=%s", (code,)).fetchone()
        return c.execute(
            "insert into agent_products(agent_id,workspace_id,environment,provider_product_id,checkout_url,name,"
            "description,price_usd,status) values (%s,%s,%s,%s,%s,%s,%s,6.99,%s) returning id",
            (a["id"], a["workspace_id"], env, pid, checkout, name, description, status)).fetchone()["id"]


def test_store_lists_only_active_products_of_the_environment(database, seeded):
    live = _add(database, "B", "p1", "Caregiver Organizer")
    _add(database, "A", "p2", "Archived Planner", status="archived")
    _add(database, "C", "p3", "Sandbox Toolkit", env="sandbox")
    _add(database, "C", "p4", "No Link Toolkit", checkout=None)
    r = _client(database).get("/store")
    assert r.status_code == 200 and "max-age" in r.headers["cache-control"]
    assert "Caregiver Organizer" in r.text and f"/p/{live}" in r.text and "$6.99" in r.text
    for hidden in ("Archived Planner", "Sandbox Toolkit", "No Link Toolkit"):
        assert hidden not in r.text


def test_empty_store_still_renders(database, seeded):
    r = _client(database).get("/store")
    assert r.status_code == 200 and "check back soon" in r.text


def test_product_page_escapes_agent_text_and_has_structured_data(database, seeded):
    pid = _add(database, "B", "p1", "Organizer <script>alert(1)</script>")
    c = _client(database)
    r = c.get(f"/store/p/{pid}")
    assert r.status_code == 200
    assert "<script>alert(1)" not in r.text and "&lt;script&gt;" in r.text
    assert "&lt;b&gt;10&lt;/b&gt;" in r.text
    assert '"@type": "Product"' in r.text and '"priceCurrency": "USD"' in r.text
    assert f'<link rel="canonical" href="{BASE}/p/{pid}">' in r.text
    assert c.get("/store/p/not-a-uuid").status_code == 404
    assert c.get("/store/p/00000000-0000-0000-0000-000000000000").status_code == 404


def test_sitemap_and_robots(database, seeded):
    pid = _add(database, "C", "p1", "Supplier Vetting Toolkit")
    c = _client(database)
    sm = c.get("/store/sitemap.xml")
    assert sm.status_code == 200 and sm.headers["content-type"].startswith("application/xml")
    assert f"<loc>{BASE}/</loc>" in sm.text and f"<loc>{BASE}/p/{pid}</loc>" in sm.text
    assert f"Sitemap: {BASE}/sitemap.xml" in c.get("/store/robots.txt").text
