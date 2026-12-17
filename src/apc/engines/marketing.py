"""Agent-run marketing (owner 2026-12-17): each agent picks its own channels and writes its own posts.

Agents never hold social-media credentials and never post directly. propose_marketing_post stores a
ready-to-publish post; the owner gets it in Telegram, publishes it himself on the channel the agent
named (or rejects it), and the agent sees the outcome with list_my_marketing_posts. If an agent needs a
channel account that does not exist yet, it asks with request_approval (credential_access).
"""
from __future__ import annotations

import re
from uuid import UUID

from apc.engines.market_guard import REFUSAL, off_market
from apc.engines.product_policy import policy_violation
from apc.tools.base import ToolContext, ToolResult, ToolSpec, schema
from apc.tools.builtin import NS, S, _json, _rows

MAX_PENDING = 5
MAX_PER_DAY = 6

# Outreach that would be spam or deception regardless of the channel.
_FORBIDDEN = [
    (re.compile(r"\b(dm|direct message|cold (email|message|outreach)|mass (email|message|dm)|message every|"
                r"email list (purchase|buy)|bought list|scrape(d)? (emails|contacts))\b", re.I),
     "Unsolicited direct messages, cold outreach or bought/scraped contact lists are not allowed. "
     "Propose public posts on accounts or communities where self-promotion is allowed."),
    (re.compile(r"\b(fake|paid|incentivi[sz]ed) (review|testimonial|rating)s?\b|\b5[- ]star reviews? for\b", re.I),
     "Fake or incentivised reviews are not allowed."),
    (re.compile(r"\b(guaranteed (income|profit|results)|get rich|limited time only.*(today|now)!{2,})", re.I),
     "Misleading claims are not allowed. Describe the product honestly."),
]


def _screen(*texts: str) -> str | None:
    joined = "\n".join(t for t in texts if t)
    for rx, why in _FORBIDDEN:
        if rx.search(joined):
            return why
    return None


def propose_marketing_post(ctx: ToolContext, a: dict) -> ToolResult:
    channel, content, goal = a["channel"].strip(), a["content"].strip(), a["goal"].strip()
    target = (a.get("target") or "").strip() or None
    link = (a.get("link_url") or "").strip() or None
    if not 1 <= len(channel) <= 60:
        return ToolResult("channel must be 1-60 characters, e.g. 'X', 'Pinterest', 'LinkedIn', 'Reddit r/smallbusiness'.",
                          is_error=True)
    if not 10 <= len(content) <= 3000:
        return ToolResult("content must be 10-3000 characters: the exact text to publish.", is_error=True)
    if len(goal) < 10:
        return ToolResult("goal must say what this post should achieve and how you will measure it.", is_error=True)
    if link and not link.startswith("https://"):
        return ToolResult("link_url must start with https://", is_error=True)
    why = _screen(channel, target or "", content, goal) or policy_violation(content)
    if why:
        return ToolResult(why, is_error=True)
    if off_market(content, goal):
        return ToolResult(REFUSAL, is_error=True)
    product_id = None
    if a.get("product_id"):
        try:
            product_id = str(UUID(a["product_id"]))
        except ValueError:
            return ToolResult("product_id must be the UUID from list_my_products (or null).", is_error=True)
        if not _rows(ctx, "select 1 from agent_products where id=%s and agent_id=%s", (product_id, str(ctx.agent_id))):
            return ToolResult("That product is not one of yours.", is_error=True)
    counts = _rows(ctx, "select count(*) filter (where status='pending') as pending, "
                        "count(*) filter (where created_at > now() - interval '1 day') as today "
                        "from marketing_posts where agent_id=%s", (str(ctx.agent_id),))[0]
    if counts["pending"] >= MAX_PENDING:
        return ToolResult(f"You already have {counts['pending']} posts waiting for the owner (limit {MAX_PENDING}). "
                          "Wait for decisions; meanwhile improve your product or research channels.", is_error=True)
    if counts["today"] >= MAX_PER_DAY:
        return ToolResult(f"Daily limit of {MAX_PER_DAY} proposed posts reached. Quality over volume.", is_error=True)
    with ctx.db.session(ctx.db.system_principal()) as c:
        row = c.execute(
            "insert into marketing_posts(challenge_id,agent_id,workspace_id,product_id,channel,target,content,link_url,goal) "
            "values (%s,%s,%s,%s,%s,%s,%s,%s,%s) returning id, status",
            (str(ctx.challenge_id), str(ctx.agent_id), str(ctx.workspace_id), product_id, channel, target, content,
             link, goal)).fetchone()
    return ToolResult(_json({"post_id": str(row["id"]), "status": row["status"],
                             "note": "X posts are published automatically on the store's X account when it is connected; "
                                     "posts for other channels go to the owner, who publishes or rejects them. "
                                     "Check list_my_marketing_posts later; continue other work meanwhile."}))


def list_my_marketing_posts(ctx: ToolContext, a: dict) -> ToolResult:
    rows = _rows(ctx, "select id, channel, target, left(content, 200) as content, link_url, goal, status, created_at, "
                      "decided_at, published_url, publish_cost_usd, publish_error from marketing_posts where agent_id=%s order by created_at desc limit 30",
                 (str(ctx.agent_id),))
    return ToolResult(_json(rows))


def marketing_tools() -> list[ToolSpec]:
    return [
        ToolSpec("propose_marketing_post",
                 "Marketing is your job: you choose the channels and write the posts. This sends one ready-to-publish "
                 "post for the store's accounts. Channel 'X': once the store's X account is connected the platform "
                 "posts it automatically and charges X's API fee to your budget (USD 0.015 per post, USD 0.20 if it "
                 "contains a link; at most 280 characters, each link counts as 23). Other channels: the owner "
                 "publishes it himself or rejects it. Write the exact final text in the channel's style and language, include the checkout or store "
                 "link, and say the goal and how you will measure it. Public posts only: no direct messages, cold "
                 "outreach, bought lists, fake reviews or misleading claims, and follow each community's self-promotion "
                 "rules. If a channel needs an account the owner does not have yet, ask with request_approval "
                 f"(credential_access) first. Limits: {MAX_PENDING} pending, {MAX_PER_DAY} per day.",
                 schema({"channel": S, "target": NS, "content": S, "link_url": NS, "goal": S,
                         "product_id": {"type": ["string", "null"],
                                        "description": "UUID from list_my_products, or null"}}),
                 propose_marketing_post, risk_level=2, rate_limit_per_hour=6),
        ToolSpec("list_my_marketing_posts", "Your marketing posts: status (pending, published, rejected, failed), the published link, its cost, and any error.",
                 schema({}), list_my_marketing_posts),
    ]
