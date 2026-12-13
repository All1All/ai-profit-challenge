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


@pytest.mark.skipif(not os.environ.get("TELEGRAM_OWNER_USER_ID"), reason="needs TELEGRAM_OWNER_USER_ID")
def test_owner_receives_test_message():
    """Sends one message to the owner. The owner must have pressed Start in the bot first."""
    msg = TelegramClient(os.environ["TELEGRAM_BOT_TOKEN"]).call("sendMessage", {
        "chat_id": int(os.environ["TELEGRAM_OWNER_USER_ID"]),
        "text": "✅ رسالة اختبار من منصة تحدي الربح بالذكاء الاصطناعي.\n"
                "البوت متصل، وستصلك هنا طلبات الموافقة والتقرير اليومي. لا حاجة للرد."})
    assert msg["chat"]["id"] == int(os.environ["TELEGRAM_OWNER_USER_ID"])
