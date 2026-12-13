"""D-041: agents never contact the owner's clients and never compete with the owner's service lines."""
from __future__ import annotations

import hashlib

from db_helpers import acting, expect_error


def one(conn, sql, *args):
    return conn.execute(sql, args).fetchone()[0]


def protect(db, ids, kind, value):
    with acting(db, ids.p_owner):
        return one(db, "select protect_owner_entity(%s,%s,%s)", ids.challenge, kind, value)


def opp(db, ids, title):
    """An opportunity of agent C that meets the usual selection rules (2 research records, a 30-day estimate)."""
    o = one(db, """insert into opportunities(agent_id,workspace_id,title,market,realistic_customers_30d,score_demand,
        score_willingness_to_pay,score_competition,score_entry_barriers,score_startup_cost,score_time_to_revenue,
        score_margin,score_recurring,score_scalability,score_skill_fit,score_legal_platform,score_risk)
        values (%s,%s,%s,'SA',5,5,5,5,5,5,5,5,5,5,5,5,5) returning id""", ids.agent_C, ids.ws_C, title)
    for i in range(2):
        db.execute("insert into market_research(agent_id,workspace_id,opportunity_id,topic,market,summary) "
                   "values (%s,%s,%s,%s,'SA','evidence')", (ids.agent_C, ids.ws_C, o, f"t{i}"))
    return o


def test_only_owner_manages_and_reads_the_list(db, ids):
    protect(db, ids, "client_email", "  Buyer@Client.SA ")
    assert one(db, "select value from owner_protected_entities") == "buyer@client.sa"
    with acting(db, ids.p_A):
        assert one(db, "select count(*) from owner_protected_entities") == 0
        with expect_error(db, "only the owner"):
            db.execute("select protect_owner_entity(%s,'client_name','x corp')", (ids.challenge,))
    with acting(db, ids.p_M):
        assert one(db, "select count(*) from owner_protected_entities") == 0
    with acting(db, ids.p_owner):
        assert one(db, "select count(*) from owner_protected_entities") == 1


def test_protected_client_cannot_become_a_customer(db, ids):
    protect(db, ids, "client_email", "buyer@client.sa")
    protect(db, ids, "client_name", "Gulf  Trading Co")
    h = hashlib.sha256(b"buyer@client.sa").hexdigest()
    with expect_error(db, "owner's existing clients"):
        db.execute("insert into customers(agent_id,workspace_id,display_name,contact_email_hash) values (%s,%s,'Someone',%s)",
                   (ids.agent_C, ids.ws_C, h))
    with expect_error(db, "owner's existing clients"):
        db.execute("insert into customers(agent_id,workspace_id,display_name) values (%s,%s,'gulf trading co')",
                   (ids.agent_C, ids.ws_C))
    db.execute("insert into customers(agent_id,workspace_id,display_name) values (%s,%s,'Another Buyer')", (ids.agent_C, ids.ws_C))


def test_contact_check_answers_yes_or_no(db, ids):
    protect(db, ids, "client_domain", "https://www.client.sa/about")
    protect(db, ids, "client_email", "ceo@other.com")
    with acting(db, ids.p_A):
        chk = lambda e, h, n: one(db, "select owner_contact_blocked(%s,%s,%s,%s)", ids.agent_A, e, h, n)  # noqa: E731
        assert chk(["sales@client.sa"], [], []) is True
        assert chk([], ["https://shop.client.sa/x"], []) is True          # subdomain
        assert chk([hashlib.sha256(b"ceo@other.com").hexdigest()], [], []) is True
        assert chk(["someone@notclient.sa"], ["myclient.sa"], ["Client"]) is False
        with expect_error(db, "not allowed"):
            db.execute("select owner_contact_blocked(%s,'{}','{}','{}')", (ids.agent_B,))


def test_opportunity_competing_with_owner_services_cannot_be_selected(db, ids):
    protect(db, ids, "service_line", "Power BI dashboards")
    clash = opp(db, ids, "Power BI dashboards for clinics")
    other = opp(db, ids, "Bookkeeping clean-up service for clinics")
    with expect_error(db, "competes with the owner"):
        db.execute("update opportunities set status='selected' where id=%s", (clash,))
    db.execute("update opportunities set status='selected' where id=%s", (other,))
    renamed = opp(db, ids, "Clinic reporting")
    db.execute("update opportunities set status='selected' where id=%s", (renamed,))
    with expect_error(db, "competes with the owner"):          # renaming a selected one into the owner's line
        db.execute("update opportunities set title='We build power bi dashboards' where id=%s", (renamed,))
    # a deactivated line no longer blocks
    with acting(db, ids.p_owner):
        eid = one(db, "select id from owner_protected_entities where kind='service_line'")
        db.execute("select unprotect_owner_entity(%s)", (eid,))
    db.execute("update opportunities set status='selected' where id=%s", (clash,))


def test_empty_list_blocks_nothing(db, ids):
    o = opp(db, ids, "Excel automation for retailers")
    db.execute("update opportunities set status='selected' where id=%s", (o,))
    db.execute("insert into customers(agent_id,workspace_id,display_name) values (%s,%s,'Any Buyer')", (ids.agent_C, ids.ws_C))


def test_agents_cannot_probe_the_service_list(db, ids):
    protect(db, ids, "service_line", "power bi dashboards")
    with acting(db, ids.p_C):
        with expect_error(db, "permission denied"):
            db.execute("select owner_service_conflict(%s,'power bi dashboards')", (ids.challenge,))
