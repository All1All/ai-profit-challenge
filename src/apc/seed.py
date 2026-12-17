"""Create a challenge with the three competitors, the Competition Manager, staff principals,
budgets and baseline tool permissions. Idempotency is not attempted: run once per challenge.

The challenge is created in status 'draft'. It only becomes 'active' after the owner approves
the production readiness checklist (Phase 8).
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Iterable

import psycopg

from apc.tools.base import ToolSpec

AGENTS = [
    {
        "code": "A", "name": "The Entrepreneur", "kind": "competitor",
        "persona": "Builder of scalable digital business assets.",
        "mission": ("Build scalable digital assets outside business analytics and automation that earn verified, "
                    "preferably recurring, revenue."),
        # D-041: A and B stay away from the owner's field (Excel, Power BI, automation services).
        "focus": ["digital education products", "online courses and study guides", "exam preparation materials",
                  "printable and digital templates for consumers", "creator tools", "consumer micro-saas",
                  "subscription content"],
    },
    {
        "code": "B", "name": "The Growth Hacker", "kind": "competitor",
        "persona": "Demand finder who earns through distribution and marketing.",
        "mission": "Discover consumer demand and generate verified revenue through content, distribution and e-commerce.",
        "focus": ["content monetization", "newsletters and short video", "affiliate marketing for consumer products",
                  "e-commerce storefronts", "print on demand", "marketing of digital products to consumers"],
    },
    {
        "code": "C", "name": "The Opportunity Hunter", "kind": "competitor",
        "persona": "Problem hunter who turns business pain into paid services.",
        "mission": "Discover commercial problems and turn them into paid services with verified revenue.",
        "focus": ["b2b services", "excel automation", "power bi dashboards", "procurement analytics",
                  "ai automation", "n8n workflows", "business process automation", "data analysis services"],
    },
    {
        "code": "M", "name": "Competition Manager", "kind": "manager",
        "persona": "Neutral, non-competing supervisor.",
        "mission": "Monitor, verify, report and enforce the rules fairly. Never do commercial work for a competitor.",
        "focus": [],
    },
]


@dataclass
class SeedResult:
    challenge_id: str
    agents: dict[str, str]          # code -> agent_id
    agent_principals: dict[str, str]
    owner_principal: str
    system_principal: str
    financial_controller_principal: str


def seed_challenge(conn: psycopg.Connection, tools: Iterable[ToolSpec], *, name: str = "AI Profit Challenge",
                   budget_usd: Decimal = Decimal("100.00"), owner_telegram_user_id: int | None = None) -> SeedResult:
    q = lambda sql, *a: conn.execute(sql, a).fetchone()  # noqa: E731
    challenge = q("insert into challenges(name, initial_budget_per_agent_usd) values (%s,%s) returning id",
                  name, budget_usd)[0]
    tool_specs = list(tools)
    for t in tool_specs:
        conn.execute(
            "insert into tools(code,name,description,risk_level,requires_approval,is_shared) values (%s,%s,%s,%s,%s,true) "
            "on conflict (code) do nothing",
            (t.name, t.name, t.description, t.risk_level, t.risk_level >= 4))
    agents, principals = {}, {}
    for a in AGENTS:
        ws = q("insert into workspaces(challenge_id,kind,name) values (%s,%s,%s) returning id",
               challenge, "agent" if a["kind"] == "competitor" else "control", f"workspace-{a['code']}")[0]
        ag = q("insert into agents(challenge_id,workspace_id,code,name,kind,status) values (%s,%s,%s,%s,%s,'active') returning id",
               challenge, ws, a["code"], a["name"], a["kind"])[0]
        conn.execute("insert into agent_profiles(agent_id,persona,primary_mission,initial_focus) values (%s,%s,%s,%s)",
                     (ag, a["persona"], a["mission"], a["focus"]))
        pr = q("insert into principals(kind,display_name,agent_id) values ('agent',%s,%s) returning id",
               f"agent-{a['code']}", ag)[0]
        conn.execute("insert into principal_roles(principal_id,role_code,challenge_id) values (%s,%s,%s)",
                     (pr, "agent" if a["kind"] == "competitor" else "competition_manager", challenge))
        if a["kind"] == "competitor":
            b = q("insert into budgets(challenge_id,agent_id,workspace_id,approved_limit_usd) values (%s,%s,%s,%s) returning id",
                  challenge, ag, ws, budget_usd)[0]
            conn.execute("insert into budget_transactions(budget_id,agent_id,tx_type,amount_usd,description) "
                         "values (%s,%s,'allocation',%s,'Initial competition allocation')", (b, ag, budget_usd))
        # Baseline: every low-risk tool the agent kind may use; higher risk needs an approval.
        for t in tool_specs:
            if t.risk_level <= 2 and a["kind"] in t.agent_kinds:
                conn.execute(
                    "insert into agent_permissions(agent_id,workspace_id,permission_code,resource_type,max_risk_level) "
                    "values (%s,%s,%s,%s,%s)", (ag, ws, t.permission_code, t.resource_type, t.risk_level))
        # Provider-hosted web search/fetch for market research (no egress from our servers).
        conn.execute("insert into agent_permissions(agent_id,workspace_id,permission_code,resource_type,max_risk_level) "
                     "values (%s,%s,'tool:web_research','tool',1)", (ag, ws))
        agents[a["code"]], principals[a["code"]] = str(ag), str(pr)
    conn.execute("insert into workspaces(challenge_id,kind,name) values (%s,'shared','shared-knowledge')", (challenge,))

    def staff(display, kind, role, global_role=False, tg=None):
        p = q("insert into principals(kind,display_name,telegram_user_id) values (%s,%s,%s) returning id", kind, display, tg)[0]
        conn.execute("insert into principal_roles(principal_id,role_code,challenge_id) values (%s,%s,%s)",
                     (p, role, None if global_role else challenge))
        return str(p)

    owner = staff("owner", "human", "owner", tg=owner_telegram_user_id)
    conn.execute("insert into principal_roles(principal_id,role_code,challenge_id) values (%s,'financial_controller',%s)",
                 (owner, challenge))
    system = staff("platform-system", "service", "system", global_role=True)
    return SeedResult(str(challenge), agents, principals, owner, system, owner)
