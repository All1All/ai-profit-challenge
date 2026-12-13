"""Register the Control API webhook with Telegram (run once per environment).

Usage: TELEGRAM_BOT_TOKEN=... TELEGRAM_WEBHOOK_SECRET=... python scripts/set_telegram_webhook.py https://api.example.com
Only callback queries (button presses) are delivered; the secret is checked on every update.
"""
import os
import sys

from apc.notify.telegram import TelegramClient

if __name__ == "__main__":
    base = sys.argv[1].rstrip("/")
    if not base.startswith("https://"):
        sys.exit("webhook URL must be https")
    client = TelegramClient(os.environ["TELEGRAM_BOT_TOKEN"])
    client.call("setWebhook", {"url": f"{base}/telegram/webhook", "secret_token": os.environ["TELEGRAM_WEBHOOK_SECRET"],
                               "allowed_updates": ["callback_query"], "drop_pending_updates": True})
    print("webhook set")
