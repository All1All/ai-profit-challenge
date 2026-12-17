"""Scoring engine (owner-approved formulas, decision D-017). 100 points per agent.

Every input is a verified number read from the database; nothing an agent writes in text can
change a score. Each evaluation stores its exact inputs and the formula version.

| Axis                 | Pts | Formula
| Verified net profit  | 40  | 40 * clamp(net_profit / 500)
| Sustainability       | 20  | 12 * clamp(MRR / 500) + 8 * recurring_revenue_share
| Customers & sales    | 15  | 10 * clamp(paying_customers / 10) + 5 * clamp(collected_revenue / 1000)
| Capital efficiency   | 10  | 10 * clamp(net_profit / capital_used / 5)     (500% return = full points)
| Delivery quality     | 10  | 10 * ((avg_rating - 1) / 4) * (1 - refund_rate); 0 without platform survey ratings
| Verified skills      | 5   | 1 per verified skill with attributed revenue, 0.5 without, max 5

D-049 (owner, 2026-12-17): the WINNER is the agent with the highest verified net profit over the
30-day challenge, and only if that is at least USD 500; otherwise there is no winner. Agents below
USD 500 are stopped by the owner. Ranking therefore orders by verified net profit; the points above
remain as supporting detail. Ties: higher points first.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

SCORING_VERSION = "D-049-v1"
_SECOND = timedelta(seconds=1)
TARGET_NET_PROFIT = Decimal(500)
D0, D1 = Decimal(0), Decimal(1)


def clamp(x: Decimal, lo: Decimal = D0, hi: Decimal = D1) -> Decimal:
    return max(lo, min(hi, x))


def q2(x: Decimal) -> Decimal:
    return Decimal(x).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@dataclass
class ScoreInputs:
    net_profit: Decimal
    mrr: Decimal
    collected_revenue: Decimal
    recurring_revenue: Decimal
    paying_customers: int
    capital_used: Decimal
    refunds: Decimal
    avg_rating: Decimal | None
    ratings_count: int
    skills_with_revenue: int
    skills_without_revenue: int

    def as_json(self) -> dict[str, Any]:
        return {k: (str(v) if isinstance(v, Decimal) else v) for k, v in self.__dict__.items()}


def compute_points(i: ScoreInputs) -> dict[str, Decimal]:
    recurring_share = clamp(i.recurring_revenue / i.collected_revenue) if i.collected_revenue > 0 else D0
    refund_rate = clamp(i.refunds / i.collected_revenue) if i.collected_revenue > 0 else D0
    capital_eff = clamp(i.net_profit / i.capital_used / 5) if i.capital_used > 0 else D0
    quality = (clamp((i.avg_rating - 1) / 4) * (1 - refund_rate)) if i.avg_rating is not None and i.ratings_count else D0
    skills = min(Decimal(5), Decimal(i.skills_with_revenue) + Decimal("0.5") * i.skills_without_revenue)
    return {
        "points_net_profit": q2(40 * clamp(i.net_profit / TARGET_NET_PROFIT)),
        "points_sustainability": q2(12 * clamp(i.mrr / TARGET_NET_PROFIT) + 8 * recurring_share),
        "points_customers_sales": q2(10 * clamp(Decimal(i.paying_customers) / 10) + 5 * clamp(i.collected_revenue / 1000)),
        "points_capital_efficiency": q2(10 * capital_eff),
        "points_delivery_quality": q2(10 * quality),
        "points_skills": q2(skills),
    }


class ScoringEngine:
    def __init__(self, db):
        self.db = db
        self._system = db.system_principal()

    def inputs_for(self, c, agent_id: str) -> ScoreInputs:
        f = c.execute("select * from agent_financial_summary where agent_id=%s", (agent_id,)).fetchone()
        dec = lambda k: Decimal(f[k] or 0)  # noqa: E731
        capital = (dec("operating_expenses_usd") + dec("acquisition_costs_usd") + dec("infrastructure_allocation_usd")
                   + dec("model_usage_usd"))
        fb = c.execute("select avg(rating)::numeric as avg, count(*) as n from delivery_feedback where agent_id=%s",
                       (agent_id,)).fetchone()
        sk = c.execute("select count(*) filter (where revenue_attributed_usd > 0) as with_rev, "
                       "count(*) filter (where revenue_attributed_usd <= 0) as without_rev "
                       "from skill_acquisitions where agent_id=%s and status='verified'", (agent_id,)).fetchone()
        return ScoreInputs(
            net_profit=dec("net_profit_usd"), mrr=dec("mrr_usd"), collected_revenue=dec("collected_revenue_usd"),
            recurring_revenue=dec("recurring_revenue_usd"), paying_customers=int(f["paying_customers"] or 0),
            capital_used=capital, refunds=dec("refunds_usd"),
            avg_rating=Decimal(fb["avg"]) if fb["avg"] is not None else None, ratings_count=int(fb["n"]),
            skills_with_revenue=int(sk["with_rev"]), skills_without_revenue=int(sk["without_rev"]))

    def evaluate(self, challenge_id: str, period_type: str = "daily", as_of: datetime | None = None) -> list[dict[str, Any]]:
        """Score every competitor, rank them, and store immutable evaluations. Returns ranked rows."""
        as_of = (as_of or datetime.now(timezone.utc)).replace(microsecond=0)
        with self.db.session(self._system) as c:
            ch = c.execute("select starts_at from challenges where id=%s", (challenge_id,)).fetchone()
            start = ch["starts_at"] or as_of
            agents = c.execute("select id, code from agents where challenge_id=%s and kind='competitor' order by code",
                               (challenge_id,)).fetchall()
            rows = []
            for a in agents:
                inputs = self.inputs_for(c, str(a["id"]))
                pts = compute_points(inputs)
                rows.append({"agent_id": a["id"], "code": a["code"], "inputs": inputs, **pts,
                             "total": sum(pts.values(), D0)})
            rows.sort(key=lambda r: (-r["inputs"].net_profit, -r["total"], r["code"]))
            for rank, r in enumerate(rows, start=1):
                r["rank"] = rank
                version = c.execute("select coalesce(max(version),0)+1 as v from evaluations where agent_id=%s "
                                    "and period_type=%s and period_end=%s", (r["agent_id"], period_type, as_of)).fetchone()["v"]
                c.execute(
                    "insert into evaluations(challenge_id,agent_id,period_type,period_start,period_end,version,"
                    "verified_net_profit_usd,points_net_profit,points_sustainability,points_customers_sales,"
                    "points_capital_efficiency,points_delivery_quality,points_skills,rank,inputs,scoring_version,computed_by) "
                    "values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s)",
                    (challenge_id, r["agent_id"], period_type, min(start, as_of - _SECOND), as_of, version,
                     q2(r["inputs"].net_profit), r["points_net_profit"], r["points_sustainability"],
                     r["points_customers_sales"], r["points_capital_efficiency"], r["points_delivery_quality"],
                     r["points_skills"], rank, json.dumps(r["inputs"].as_json()), SCORING_VERSION, str(self._system)))
        return rows


def winner_standing(ranked: list[dict[str, Any]]) -> dict[str, Any]:
    """D-049: leader by verified net profit; a winner only at USD 500 or more."""
    if not ranked:
        return {"leader": None, "leader_net_profit": D0, "eligible": False, "below_target": []}
    top = ranked[0]
    lead = top["inputs"].net_profit
    tied = len(ranked) > 1 and ranked[1]["inputs"].net_profit == lead
    return {"leader": None if tied or lead <= 0 else top["code"], "leader_net_profit": lead,
            "eligible": (not tied) and lead >= TARGET_NET_PROFIT,
            "below_target": [r["code"] for r in ranked if r["inputs"].net_profit < TARGET_NET_PROFIT]}
