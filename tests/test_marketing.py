"""Agent-run marketing (owner 2026-12-17): agents propose posts, the owner publishes them himself via Telegram."""
from __future__ import annotations

import json

import pytest

from apc.engines.marketing import MAX_PENDING, marketing_tools
from apc.notify.telegram import ApprovalBot, TelegramSettings
from apc.runtime import prompts
from helpers import agent_ctx, scalar
from test_phase5 import OWNER_TG, SECRET, FakeTelegram, owner_on_telegram

TOOLS = {t.name: t for t in marketing_tools()}


def _args(**kw):
    base = {"channel": "Pinterest", "target": "store account",
            "content": "Organise a parent's medications with 10 printable trackers. Instant download.",
            "link_url": "https://three-challenge-store.netlify.app/", "product_id": None,
            "goal": "Get 20 store visits this week, measured by checkout link clicks."}
    return {**base, **kw}


def _propose(db, seeded, code="B", **kw):
    return TOOLS["propose_marketing_post"].handler(agent_ctx(db, seeded, code), _args(**kw))


def test_agent_proposes_a_post_and_sees_only_its_own(database, seeded):
    r = _propose(database, seeded)
    assert not r.is_error, r.content
    assert json.loads(r.content)["status"] == "pending"
    mine = json.loads(TOOLS["list_my_marketing_posts"].handler(agent_ctx(database, seeded, "B"), {}).content)
    theirs = json.loads(TOOLS["list_my_marketing_posts"].handler(agent_ctx(database, seeded, "A"), {}).content)
    assert len(mine) == 1 and mine[0]["channel"] == "Pinterest" and theirs == []


@pytest.mark.parametrize("content", [
    "We will DM every bakery owner in Riyadh with this offer today.",
    "Buy now and leave a 5-star review for a free bonus. Fake reviews welcome.",
    "Guaranteed income from this template within a week!",
])
def test_spam_and_deception_are_refused(database, seeded, content):
    r = _propose(database, seeded, content=content)
    assert r.is_error
    assert scalar(database, "select count(*) from marketing_posts") == 0


def test_owner_service_lines_and_limits(database, seeded):
    assert not _propose(database, seeded, content="Our Power BI dashboard service for your shop, book now.").is_error  # D-049
    for i in range(MAX_PENDING - 1):
        assert not _propose(database, seeded, content=f"Printable caregiver tracker post number {i} with tips.").is_error
    r = _propose(database, seeded, content="One more printable caregiver tracker post with tips.")
    assert r.is_error and "waiting for the owner" in r.content


def test_foreign_product_is_refused(database, seeded):
    with database.admin() as c:
        a = c.execute("select id, workspace_id from agents where code='A'").fetchone()
        pid = c.execute("insert into agent_products(agent_id,workspace_id,environment,provider_product_id,name,description,"
                        "price_usd) values (%s,%s,'production','p1','Planner','A planner for Ramadan days.',5) returning id",
                        (a["id"], a["workspace_id"])).fetchone()["id"]
    assert "not one of yours" in _propose(database, seeded, "B", product_id=str(pid)).content


def test_agents_cannot_write_posts_directly(database, seeded):
    import psycopg
    ctx = agent_ctx(database, seeded, "B")
    with pytest.raises(psycopg.Error):
        with database.session(ctx.principal_id) as c:
            c.execute("insert into marketing_posts(challenge_id,agent_id,workspace_id,channel,content,goal) "
                      "values (%s,%s,%s,'X','some post text here','some goal text here')",
                      (str(ctx.challenge_id), str(ctx.agent_id), str(ctx.workspace_id)))


def test_owner_gets_the_post_in_telegram_and_marks_it_published(database, seeded):
    owner_on_telegram(database, seeded)
    post_id = json.loads(_propose(database, seeded).content)["post_id"]
    api = FakeTelegram()
    bot = ApprovalBot(database, api, TelegramSettings(SECRET))
    assert bot.notify_marketing_posts() == 1 and bot.notify_marketing_posts() == 0
    sent = api.sent("sendMessage")[0]
    assert sent["chat_id"] == OWNER_TG and "Pinterest" in sent["text"] and "printable trackers" in sent["text"]
    assert sent["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == f"mp:{post_id}:p"

    stranger = {"callback_query": {"id": "q0", "from": {"id": 999}, "data": f"mp:{post_id}:p", "message": {}}}
    assert bot.handle_update(stranger)["ok"] is False
    press = {"callback_query": {"id": "q1", "from": {"id": OWNER_TG}, "data": f"mp:{post_id}:p",
                                "message": {"message_id": 101, "chat": {"id": OWNER_TG}, "text": sent["text"]}}}
    assert bot.handle_update(press)["decision"] == "published"
    assert scalar(database, "select status from marketing_posts where id=%s", post_id) == "published"
    assert bot.handle_update(press)["ok"] is False   # only once


def test_prompt_makes_marketing_the_agents_job():
    text = prompts.COMMON_RULES
    assert "propose_marketing_post" in text and "Marketing is entirely your job" in text
    assert "No direct messages" in text
