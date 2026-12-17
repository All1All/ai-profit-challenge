"""Production entry point: `uvicorn apc.api.main:app`. Configuration comes only from the environment."""
from __future__ import annotations

import os

from apc.api.app import TokenAuth, create_app
from apc.api.auth import SupabaseAuth
from apc.api.store import mount_store
from apc.db import Database
from apc.notify.telegram import ApprovalBot, TelegramClient, TelegramSettings
from apc.payments.polar import PolarClient, PolarWebhooks


def build():
    db = Database(os.environ["DATABASE_URL"], assume_role=os.environ.get("APC_ASSUME_ROLE", "false") == "true")
    bot = None
    if os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_WEBHOOK_SECRET"):
        owner_chat = os.environ.get("TELEGRAM_OWNER_USER_ID")
        bot = ApprovalBot(db, TelegramClient(os.environ["TELEGRAM_BOT_TOKEN"]),
                          TelegramSettings(os.environ["TELEGRAM_WEBHOOK_SECRET"], int(owner_chat) if owner_chat else None))
    supabase_url = os.environ.get("SUPABASE_URL")
    supabase_auth = SupabaseAuth.for_project(db, supabase_url) if supabase_url else None
    origins = [o.strip() for o in os.environ.get("APC_DASHBOARD_ORIGINS", "").split(",") if o.strip()]
    polar = None
    if os.environ.get("POLAR_WEBHOOK_SECRET"):
        polar = PolarWebhooks(db, PolarClient.from_env(), environment=os.environ.get("POLAR_ENVIRONMENT", "sandbox"),
                              notify=bot.notify_owner if bot else None,
                              test_product_ids=frozenset(p.strip() for p in os.environ.get("POLAR_TEST_PRODUCT_IDS", "").split(",")
                                                         if p.strip()))
    api = create_app(db, TokenAuth.from_env(), bot, supabase_auth, origins,
                     polar=polar, polar_webhook_secret=os.environ.get("POLAR_WEBHOOK_SECRET"))
    mount_store(api, db, environment=os.environ.get("POLAR_ENVIRONMENT", "sandbox"),
                public_url=os.environ.get("STORE_PUBLIC_URL", "https://three-challenge-store.netlify.app"))
    from apc.engines.x_publisher import XAccount, XAppConfig
    x_app = XAppConfig.from_env()
    if x_app is not None:
        from apc.api.x_connect import mount_x_connect
        notify = None
        if bot is not None:
            def notify(text):
                with db.session(db.system_principal()) as c:
                    ch = c.execute("select id from challenges order by created_at desc limit 1").fetchone()
                if ch:
                    bot.notify_owner(ch["id"], text)
        mount_x_connect(api, XAccount(db, x_app), notify)
    return api


app = build() if os.environ.get("DATABASE_URL") else None
