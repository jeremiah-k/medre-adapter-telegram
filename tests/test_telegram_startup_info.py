"""Startup facts are pure snapshots, independent of the optional SDK."""

from types import SimpleNamespace

from medre.adapters.telegram.adapter import TelegramAdapter
from medre.adapters.telegram.config import SAMPLE_CHANNEL, TelegramConfig


def test_startup_facts_do_not_expose_credentials_or_unverified_identity():
    adapter = TelegramAdapter(TelegramConfig("test", (SAMPLE_CHANNEL,), "secret-token"))
    assert adapter.startup_info() == {"allowed_chats_and_topics": 1}
    adapter._session = SimpleNamespace(bot_id=99)
    adapter._accepting = True
    assert adapter.startup_info() == {"bot_id": "99", "allowed_chats_and_topics": 1}
    adapter._session.bot_id = None
    assert adapter.startup_info() == {"allowed_chats_and_topics": 1}
    adapter._session.bot_id = 99
    adapter._accepting = False
    assert adapter.startup_info() == {"allowed_chats_and_topics": 1}
