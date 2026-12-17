"""Periodic platform jobs (run every few minutes by cron or a worker loop). All idempotent."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from apc.engines.reports import DailyReporter
from apc.engines.scheduler import Scheduler
from apc.engines.x_publisher import XPublisher
from apc.notify.telegram import ApprovalBot

DAILY_REPORT_HOUR_UTC = 17   # 20:00 Riyadh time
X_CONNECT_TEXT = ("ربط حساب X للمتجر (مرة واحدة):\n"
                  "1) سجّل دخولك في المتصفح بحساب X الخاص بالمتجر، لا بحسابك الشخصي.\n"
                  "2) افتح الرابط واضغط Authorize خلال 30 دقيقة:\n{url}\n"
                  "إن انتهت المدة يصلك رابط جديد بعد 12 ساعة.")


def run_periodic(db, challenge_id: str, bot: ApprovalBot | None = None, now: datetime | None = None,
                 x_publisher: XPublisher | None = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    out: dict[str, Any] = {"scheduled": Scheduler(db).run(challenge_id, now).created}
    # D-050 automatic policy: free low-risk requests are decided by the system before anything reaches the owner.
    with db.session(db.system_principal()) as c:
        out["auto_approved"] = c.execute("select auto_decide_approvals(%s) as n", (challenge_id,)).fetchone()["n"]
    acc = x_publisher.account if x_publisher is not None else None
    if acc is not None and bot is not None and acc.link_due(challenge_id, now):
        bot.notify_owner(challenge_id, X_CONNECT_TEXT.format(url=acc.authorize_url(challenge_id)))
        out["x_connect_link_sent"] = True
    x_on = x_publisher is not None and x_publisher.enabled(challenge_id)
    if x_on:
        out["x_posts"] = x_publisher.run(challenge_id)
    if bot is not None:
        out["approvals_sent"] = bot.notify_pending()
        out["marketing_posts_sent"] = bot.notify_marketing_posts(skip_x=x_on)
    with db.session(db.system_principal()) as c:
        status = c.execute("select status from challenges where id=%s", (challenge_id,)).fetchone()["status"]
        done_today = c.execute("select 1 from reports where challenge_id=%s and report_type='daily' and agent_id is null "
                               "and (period_end at time zone 'UTC')::date = %s", (challenge_id, now.date())).fetchone()
    if status in ("active", "sustainability") and now.hour >= DAILY_REPORT_HOUR_UTC and not done_today:
        rid = DailyReporter(db).build(challenge_id, now)
        out["daily_report"] = rid
        if bot is not None:
            bot.send_report(rid)
    return out
