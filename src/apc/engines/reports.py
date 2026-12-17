"""Daily owner report: deterministic (no model call), Arabic, built only from verified data,
ending with rule-based recommendations (the owner asked for recommendations at every step)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from apc.engines.scoring import SCORING_VERSION, ScoringEngine, winner_standing

LOW_BUDGET_USD = Decimal(10)


def _m(v: Any) -> str:
    return f"{Decimal(v or 0):,.2f}$"


def recommendations(agents: list[dict[str, Any]], pending: list[dict[str, Any]], day_of_challenge: int | None) -> list[str]:
    recs: list[str] = []
    for p in pending:
        soon = p["expires_at"] - datetime.now(timezone.utc) < timedelta(days=2)
        recs.append(f"قرّر في طلب الوكيل {p['code']} ({p['request_type']}) {'بسرعة، ' if soon else ''}"
                    f"قبل انتهائه في {p['expires_at']:%Y-%m-%d}. الطلب موجود في تيليجرام وفي اللوحة.")
    for a in agents:
        avail, revenue = Decimal(a["budget_available_usd"] or 0), Decimal(a["collected_revenue_usd"] or 0)
        if avail <= 0:
            recs.append(f"الوكيل {a['code']} متوقف لنفاد رصيده. لا تزد الميزانية إلا بطلب فيه فرصة محللة وعائد متوقع.")
        elif avail < LOW_BUDGET_USD:
            recs.append(f"رصيد الوكيل {a['code']} منخفض ({_m(avail)}). راقب إنفاقه على النماذج.")
        if day_of_challenge is not None and day_of_challenge >= 10 and revenue == 0:
            recs.append(f"الوكيل {a['code']} بلا إيراد بعد {day_of_challenge} أيام: اطلب منه في المراجعة الأسبوعية تغيير الفرصة أو تضييقها.")
        if a.get("blocked_tasks"):
            recs.append(f"لدى الوكيل {a['code']} {a['blocked_tasks']} مهام متوقفة؛ راجع أسبابها في اللوحة.")
    if not recs:
        recs.append("لا إجراء مطلوب منك اليوم. استمر في المتابعة.")
    return recs


class DailyReporter:
    def __init__(self, db):
        self.db = db
        self._system = db.system_principal()

    def build(self, challenge_id: str, as_of: datetime | None = None) -> str:
        """Score, then write the daily report row. Returns the report id."""
        as_of = as_of or datetime.now(timezone.utc)
        ranked = ScoringEngine(self.db).evaluate(challenge_id, "daily", as_of)
        with self.db.session(self._system) as c:
            ch = c.execute("select name, starts_at from challenges where id=%s", (challenge_id,)).fetchone()
            day = (as_of - ch["starts_at"]).days + 1 if ch["starts_at"] else None
            fin = {r["agent_id"]: r for r in c.execute(
                "select f.*, a.code, (select count(*) from tasks t where t.agent_id=a.id and t.status='blocked') as blocked_tasks "
                "from agent_financial_summary f join agents a on a.id=f.agent_id where a.challenge_id=%s and a.kind='competitor'",
                (challenge_id,)).fetchall()}
            pending = c.execute("select r.request_type, r.expires_at, a.code from approval_requests r join agents a on a.id=r.agent_id "
                                "where r.challenge_id=%s and r.status='pending' order by r.expires_at", (challenge_id,)).fetchall()
            spent_today = {r["agent_id"]: r["s"] for r in c.execute(
                "select agent_id, sum(cost_usd) as s from model_usage where created_at >= %s group by agent_id",
                (as_of - timedelta(days=1),)).fetchall()}

            st = winner_standing(ranked)
            if st["eligible"]:
                rule = f"الفائز حالياً: الوكيل {st['leader']} بصافي ربح {_m(st['leader_net_profit'])} (فوق 500$)."
            elif st["leader"]:
                rule = (f"المتصدر: الوكيل {st['leader']} بصافي ربح {_m(st['leader_net_profit'])}، "
                        "ولا فائز حتى يبلغ 500$.")
            else:
                rule = "لا متصدر بعد: لا يوجد ربح صافٍ متحقق يميّز وكيلاً."
            lines = [f"اليوم {day} من 30" if day else "قبل بدء المسابقة",
                     "قاعدة الفوز: أعلى صافي ربح شهري متحقق، بشرط 500$ على الأقل. من لا يبلغ 500$ يُوقَف.", rule,
                     "", "الترتيب حسب صافي الربح المتحقق (والنقاط من 100 للتفصيل):"]
            for r in ranked:
                f = fin[r["agent_id"]]
                lines.append(f"{r['rank']}. الوكيل {r['code']}: {r['total']:.2f} نقطة | صافي ربح متحقق {_m(f['net_profit_usd'])} | "
                             f"إيراد محصل {_m(f['collected_revenue_usd'])} | عملاء دافعون {f['paying_customers']} | "
                             f"رصيد متاح {_m(f['budget_available_usd'])} | تكلفة نماذج آخر 24 ساعة {_m(spent_today.get(r['agent_id']))}")
            lines += ["", f"طلبات موافقة معلّقة: {len(pending)}", "", "توصياتي:"]
            agents = [dict(fin[r["agent_id"]]) for r in ranked]
            lines += [f"- {x}" for x in recommendations(agents, pending, day)]
            if day is not None and day >= 30 and st["below_target"]:
                lines.append("- نهاية الشهر: الوكلاء تحت 500$ صافي ربح هم "
                             + "، ".join(st["below_target"]) + ". حسب قاعدتك يُوقَفون؛ القرار لك.")
            content = "\n".join(lines)
            row = c.execute(
                "insert into reports(challenge_id,report_type,period_start,period_end,title,content_md,data) "
                "values (%s,'daily',%s,%s,%s,%s,%s::jsonb) returning id",
                (challenge_id, as_of - timedelta(days=1), as_of, f"التقرير اليومي – {ch['name']} – {as_of:%Y-%m-%d}", content,
                 json.dumps({"scoring_version": SCORING_VERSION, "winner": {k: str(v) if isinstance(v, Decimal) else v
                                                                       for k, v in st.items()}}))).fetchone()
        return str(row["id"])
