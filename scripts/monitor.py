"""Run the platform health checks and alert the owner on Telegram (Phase 7).

Env:
  MONITOR_DB_URL          database to check (secret, never printed)
  MONITOR_ENV             label shown in alerts, e.g. staging
  TELEGRAM_BOT_TOKEN      bot token (secret); without it the result is only printed
  TELEGRAM_OWNER_USER_ID  owner's Telegram chat id

Usage:
  python scripts/monitor.py                     # hourly health check
  python scripts/monitor.py --backup success    # record a backup result (alerts on failure / recovery)
  python scripts/monitor.py --backup failure
Exit code 1 only when the database cannot be reached (the alert is still attempted).
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone

import psycopg

from apc.ops.health import Finding, check, decide_alert, format_alert, last_notified, record


def send(text: str) -> bool:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_OWNER_USER_ID", "").strip()
    if not token or not chat:
        print("Telegram not configured; alert not sent")
        return False
    from apc.notify.telegram import TelegramClient
    try:
        TelegramClient(token).call("sendMessage", {"chat_id": int(chat), "text": text})
        return True
    except Exception as exc:  # noqa: BLE001 - report and carry on; never print the token
        print("Telegram send failed:", type(exc).__name__, str(exc)[:200])
        return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--backup", choices=["success", "failure"])
    args = ap.parse_args()
    env = os.environ.get("MONITOR_ENV", "staging")
    dsn = os.environ.get("MONITOR_DB_URL", "").strip()
    if not dsn:
        print("MONITOR_DB_URL is not set")
        return 1
    now = datetime.now(timezone.utc)
    source = "backup" if args.backup else "monitor"

    try:
        with psycopg.connect(dsn, connect_timeout=15, autocommit=True) as conn:
            if args.backup:
                findings = [] if args.backup == "success" else [
                    Finding("backup_failed", "critical",
                            "فشل النسخ الاحتياطي اليومي أو فشل التحقق من استرجاعه. راجع سجل GitHub Actions.")]
            else:
                findings = check(conn, now=now)
            kind = decide_alert(findings, last_notified(conn, source), now)
            notified = bool(kind) and send(format_alert(kind, findings, env))
            record(conn, source, findings, notified)
    except psycopg.OperationalError as exc:
        print("Database unreachable:", str(exc).splitlines()[0] if str(exc) else type(exc).__name__)
        send(f"🔴 حرج: [{env}] لا يمكن الوصول إلى قاعدة بيانات المنصة. فحص المراقبة لم يكتمل.")
        return 1

    print(f"{source}: {len(findings)} finding(s); alert={kind or 'none'}; sent={notified}")
    for x in findings:
        print(f"  {x.severity:8s} {x.key}")      # keys only; the Arabic text goes to the owner
    return 0


if __name__ == "__main__":
    sys.exit(main())
