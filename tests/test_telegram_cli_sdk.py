"""The address command handles the pinned SDK shapes and failure mapping."""

import pytest

from medre.adapters.telegram import cli
from medre.adapters.telegram.config import SAMPLE_CHANNEL, TelegramConfig

pytestmark = pytest.mark.sdk


class FakeBot:
    """A Bot API boundary returning prepared updates and recording the request."""

    def __init__(self, updates, error=None):
        self.updates = updates
        self.error = error
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def get_updates(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.updates


def update(update_id, *, chat=-1001234567890, topic=None, text="hello"):
    from datetime import UTC, datetime

    from aiogram.types import Update

    return Update.model_validate(
        {
            "update_id": update_id,
            "message": {
                "message_id": update_id,
                "chat": {"id": chat, "type": "supergroup"},
                "date": int(datetime.now(UTC).timestamp()),
                "from": {"id": 13, "is_bot": False, "first_name": "Example sender"},
                "text": text,
                "is_topic_message": topic is not None,
                "message_thread_id": topic,
            },
        }
    )


def config(token="example-secret"):
    return TelegramConfig("telegram_bridge", (SAMPLE_CHANNEL,), token)


async def test_execute_reads_the_pinned_sdk_shapes():
    bot = FakeBot(
        [
            update(1),
            update(2, text="medre address"),
            update(3, topic=42, text="medre address"),
        ]
    )
    report = await cli.execute(config(), bot_factory=lambda _token: bot)
    assert report.addresses == ("-1001234567890", "-1001234567890/42")
    assert report.updates_seen == 3
    assert bot.calls == [
        {
            "timeout": cli.POLL_SECONDS,
            "request_timeout": cli.REQUEST_TIMEOUT,
            "limit": cli.LIMIT,
        }
    ]
    assert "offset" not in bot.calls[0]
    assert "allowed_updates" not in bot.calls[0]


async def test_execute_maps_sdk_failures_to_operator_text():
    from aiogram.exceptions import TelegramConflictError, TelegramUnauthorizedError

    conflict = TelegramConflictError(method=None, message="Conflict: secret detail")
    with pytest.raises(cli.UsageError) as raised:
        await cli.execute(
            config(), bot_factory=lambda _token: FakeBot([], error=conflict)
        )
    assert str(raised.value) == cli.CONFLICT
    assert "secret detail" not in str(raised.value)

    unauthorized = TelegramUnauthorizedError(method=None, message="Unauthorized")
    with pytest.raises(cli.UsageError) as raised:
        await cli.execute(
            config(), bot_factory=lambda _token: FakeBot([], error=unauthorized)
        )
    assert (
        str(raised.value)
        == "Telegram rejected the bot token; check the configured credential"
    )

    plain = RuntimeError("http 500 token=abc")
    with pytest.raises(cli.UsageError) as raised:
        await cli.execute(config(), bot_factory=lambda _token: FakeBot([], error=plain))
    assert str(raised.value) == cli.UNREADABLE
    assert "token=abc" not in str(raised.value)


async def test_execute_rejects_a_malformed_token_before_any_request():
    with pytest.raises(cli.UsageError) as raised:
        await cli.execute(config(token="not-a-token"))
    assert "rejected the bot token" in str(raised.value)
