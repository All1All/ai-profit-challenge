"""Live Telegram check: the bot token in the repository secret is valid (getMe only, sends nothing)."""
import os

import pytest

from apc.notify.telegram import TelegramClient

pytestmark = pytest.mark.skipif(
    os.environ.get("APC_LIVE_TESTS") != "1" or not os.environ.get("TELEGRAM_BOT_TOKEN"),
    reason="needs APC_LIVE_TESTS=1 and TELEGRAM_BOT_TOKEN")


def test_bot_token_is_valid():
    me = TelegramClient(os.environ["TELEGRAM_BOT_TOKEN"]).call("getMe", {})
    assert me["is_bot"] is True
    print(f"bot username: @{me['username']}")
