"""Platform health checks and owner alerts (Phase 7).

`check(conn)` runs read-only checks against the platform database and returns findings.
`decide_alert(...)` decides whether the owner must be told, so an unchanged problem is not
repeated every hour: alerts go out when the set of problems changes, as a reminder every
REMIND_AFTER while problems persist, and once when everything is healthy again.

The connection must be the database owner (the monitoring job), because the checks look across
all agents. Messages to the owner are Arabic (project language rule).
"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from apc.config import load_config
from apc.migrate import MIGRATIONS_DIR

REMIND_AFTER = timedelta(hours=12)
STUCK_TASK_AFTER = timedelta(hours=1)
OLD_APPROVAL_AFTER = timedelta(hours=24)
FAILED_TASKS_PER_DAY = 5
BUDGET_LOW_SHARE = Decimal("0.10")
MODEL_CAP_WARN_SHARE = Decimal("0.80")
SLOW_DB_MS = 2000
BACKUP_MAX_AGE = timedelta(hours=36)
SEVERITY_AR = {"critical": "🔴 حرج", "warning": "🟠 تنبيه"}


@dataclass(frozen=True)
class Finding:
    key: str          # stable identifier, e.g. "budget_low:A"; used to detect changes
    severity: str     # critical | warning
    text_ar: str


def _migrations_pending(c, directory: Path) -> list[str]:
    local = sorted(f.stem for f in directory.glob("*.sql"))
    recorded = {r[0] for r in c.execute("select version from public.schema_migrations")}
    return [v for v in local if v not in recorded]


def check(conn, *, now: datetime | None = None, migrations_dir: Path = MIGRATIONS_DIR) -> list[Finding]:
    now = now or datetime.now(timezone.utc)
    f: list[Finding] = []
    c = conn
    # Budget functions check the caller; act as the platform's system principal for this session.
    system = c.execute("select p.id from public.principals p join public.principal_roles r on r.principal_id = p.id "
                       "where r.role_code = 'system' and p.is_active limit 1").fetchone()
    if system:
        c.execute("select set_config('app.principal_id', %s, false)", (str(system[0]),))

    t0 = time.monotonic()
    c.execute("select 1").fetchone()
    ms = int((time.monotonic() - t0) * 1000)
    if ms > SLOW_DB_MS:
        f.append(Finding("db_slow", "warning", f"قاعدة البيانات بطيئة: {ms} ملّي ثانية لاستعلام بسيط."))

    pending = _migrations_pending(c, migrations_dir)
    if pending:
        f.append(Finding("migrations_pending", "critical",
                         f"ترحيلات غير مطبّقة على قاعدة البيانات: {', '.join(pending)}."))

    no_rls = [r[0] for r in c.execute(
        "select c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace "
        "where n.nspname = 'public' and c.relkind = 'r' and not c.relrowsecurity")]
    if no_rls:
        f.append(Finding("rls_disabled", "critical", f"جداول بدون عزل صفوف (RLS): {', '.join(no_rls)}."))

    last_backup = c.execute("select max(checked_at) filter (where ok), count(*) from public.ops_health_runs "
                            "where source = 'backup'").fetchone()
    if last_backup[1] and (last_backup[0] is None or now - last_backup[0] > BACKUP_MAX_AGE):
        f.append(Finding("backup_stale", "critical", "لا توجد نسخة احتياطية ناجحة خلال آخر 36 ساعة."))

    challenge = c.execute("select id, status from public.challenges order by created_at desc limit 1").fetchone()
    if not challenge:
        f.append(Finding("no_challenge", "warning", "لا توجد مسابقة في قاعدة البيانات."))
        return f
    challenge_id, status = challenge
    running = status in ("active", "sustainability")

    default_cap = load_config().default_daily_cap_usd
    for code, kind, limit, available, cap in c.execute(
            "select a.code, a.kind, b.approved_limit_usd, public.budget_available(b.id), b.daily_model_cap_usd "
            "from public.agents a left join public.budgets b on b.agent_id = a.id "
            "where a.challenge_id = %s and a.kind = 'competitor' order by a.code", (challenge_id,)):
        if limit is None:
            f.append(Finding(f"budget_missing:{code}", "critical", f"الوكيل {code} بلا ميزانية."))
            continue
        if available < 0:
            f.append(Finding(f"budget_negative:{code}", "critical",
                             f"رصيد الوكيل {code} سالب ({available:.2f}$). هذا خطأ يجب فحصه فوراً."))
        elif available == 0 and running:
            f.append(Finding(f"budget_empty:{code}", "critical", f"ميزانية الوكيل {code} نفدت؛ الوكيل متوقف عن الصرف."))
        elif limit > 0 and available < limit * BUDGET_LOW_SHARE and running:
            f.append(Finding(f"budget_low:{code}", "warning",
                             f"ميزانية الوكيل {code} منخفضة: {available:.2f}$ من {limit:.2f}$."))
        spent_today = c.execute("select public.model_spend_today(id) from public.agents where code = %s and challenge_id = %s",
                                (code, challenge_id)).fetchone()[0]
        day_cap = Decimal(cap) if cap is not None else default_cap
        if running and day_cap > 0 and Decimal(spent_today) >= day_cap * MODEL_CAP_WARN_SHARE:
            f.append(Finding(f"model_cap:{code}", "warning",
                             f"الوكيل {code} صرف {Decimal(spent_today):.2f}$ على النماذج اليوم من حد {day_cap:.2f}$."))

    for code, n in c.execute(
            "select a.code, count(*) from public.tasks t join public.agents a on a.id = t.agent_id "
            "where a.challenge_id = %s and t.status = 'running' and t.started_at < %s group by a.code order by 1",
            (challenge_id, now - STUCK_TASK_AFTER)):
        f.append(Finding(f"tasks_stuck:{code}", "warning", f"الوكيل {code} لديه {n} مهمة عالقة أكثر من ساعة."))

    for code, n in c.execute(
            "select a.code, count(*) from public.tasks t join public.agents a on a.id = t.agent_id "
            "where a.challenge_id = %s and t.status = 'failed' and t.finished_at > %s group by a.code "
            "having count(*) >= %s order by 1", (challenge_id, now - timedelta(days=1), FAILED_TASKS_PER_DAY)):
        f.append(Finding(f"tasks_failing:{code}", "warning", f"الوكيل {code}: {n} مهام فشلت خلال 24 ساعة."))

    old = c.execute("select count(*) from public.approval_requests where challenge_id = %s and status = 'pending' "
                    "and created_at < %s and expires_at > %s", (challenge_id, now - OLD_APPROVAL_AFTER, now)).fetchone()[0]
    if old:
        f.append(Finding("approvals_waiting", "warning", f"{old} طلب موافقة ينتظر قرارك منذ أكثر من 24 ساعة."))

    if running:
        recent = c.execute(
            "select (select count(*) from public.model_usage u join public.agents a on a.id = u.agent_id "
            "         where a.challenge_id = %s and u.created_at > %s) "
            "     + (select count(*) from public.tasks t join public.agents a on a.id = t.agent_id "
            "         where a.challenge_id = %s and t.updated_at > %s)",
            (challenge_id, now - timedelta(hours=6), challenge_id, now - timedelta(hours=6))).fetchone()[0]
        if recent == 0:
            f.append(Finding("agents_idle", "warning", "المسابقة جارية لكن لا نشاط للوكلاء منذ 6 ساعات."))
    return f


def fingerprint(findings: list[Finding]) -> str:
    return hashlib.sha256(json.dumps(sorted(x.key for x in findings)).encode()).hexdigest()[:16]


def decide_alert(findings: list[Finding], last: dict[str, Any] | None, now: datetime) -> str | None:
    """Return 'problem', 'reminder', 'recovered' or None. `last` is the last notified run."""
    fp = fingerprint(findings)
    if not findings:
        return "recovered" if last and not last["ok"] else None
    if not last or last["ok"] or last["fingerprint"] != fp:
        return "problem"
    if now - last["checked_at"] >= REMIND_AFTER:
        return "reminder"
    return None


def format_alert(kind: str, findings: list[Finding], env: str) -> str:
    if kind == "recovered":
        return f"✅ [{env}] عادت المنصة سليمة: كل فحوص المراقبة ناجحة."
    head = "⚠️" if kind == "problem" else "⏰ تذكير:"
    lines = [f"{head} [{env}] نتيجة فحص المنصة:"]
    for x in sorted(findings, key=lambda x: (x.severity != "critical", x.key)):
        lines.append(f"{SEVERITY_AR.get(x.severity, x.severity)}: {x.text_ar}")
    return "\n".join(lines)[:4000]


def last_notified(conn, source: str) -> dict[str, Any] | None:
    row = conn.execute("select checked_at, ok, fingerprint from public.ops_health_runs "
                       "where source = %s and notified order by checked_at desc limit 1", (source,)).fetchone()
    return None if not row else {"checked_at": row[0], "ok": row[1], "fingerprint": row[2]}


def record(conn, source: str, findings: list[Finding], notified: bool) -> None:
    conn.execute("insert into public.ops_health_runs(source, ok, findings, fingerprint, notified) "
                 "values (%s, %s, %s::jsonb, %s, %s)",
                 (source, not findings, json.dumps([asdict(x) for x in findings], ensure_ascii=False),
                  fingerprint(findings), notified))
