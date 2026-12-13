"""Production entry point: `uvicorn apc.api.main:app`. Configuration comes only from the environment."""
from __future__ import annotations

import os

from apc.api.app import TokenAuth, create_app
from apc.db import Database
from apc.notify.telegram import ApprovalBot, TelegramClient, TelegramSettings


def build():
    db = Database(os.environ["DATABASE_URL"], assume_role=os.environ.get("APC_ASSUME_ROLE", "false") == "true")
    bot = None
    if os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_WEBHOOK_SECRET"):
        owner_chat = os.environ.get("TELEGRAM_OWNER_USER_ID")
        bot = ApprovalBot(db, TelegramClient(os.environ["TELEGRAM_BOT_TOKEN"]),
                          TelegramSettings(os.environ["TELEGRAM_WEBHOOK_SECRET"], int(owner_chat) if owner_chat else None))
    return create_app(db, TokenAuth.from_env(), bot)


app = build() if os.environ.get("DATABASE_URL") else None
