import asyncio
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from medre.core.contracts import (
    AdapterContext,
    AdapterPermanentError,
    AdapterSendError,
    DuplicateEventError,
)
from medre.core.ingress.types import AdmissionResult
from medre.core.rendering.renderer import RenderingResult

from medre.adapters.telegram.adapter import TelegramAdapter
from medre.adapters.telegram.config import TelegramConfig

pytestmark = pytest.mark.sdk
CHAT = -1001234567890
TOPIC = 42
ADDRESS = f"{CHAT}/{TOPIC}"


@pytest.fixture
def bot(monkeypatch):
    from medre.adapters.telegram import session

    fake = SimpleNamespace(
        get_me=AsyncMock(return_value=SimpleNamespace(id=99)),
        get_webhook_info=AsyncMock(return_value=SimpleNamespace(url="")),
        get_updates=AsyncMock(side_effect=lambda **_: None),
        send_message=AsyncMock(),
        session=SimpleNamespace(close=AsyncMock()),
    )
    monkeypatch.setattr(session, "Bot", lambda _token: fake)
    return fake


def context(**kwargs):
    return AdapterContext(
        adapter_id="telegram_bridge",
        publish_inbound=AsyncMock(),
        logger=logging.getLogger(__name__),
        clock=lambda: datetime.now(UTC),
        shutdown_event=asyncio.Event(),
        **kwargs,
    )


def update(
    update_id, *, chat=CHAT, topic=TOPIC, sender=13, bot=False, kind="supergroup"
):
    from aiogram.types import Update

    return Update.model_validate(
        {
            "update_id": update_id,
            "message": {
                "message_id": update_id,
                "chat": {"id": chat, "type": kind},
                "date": int(datetime.now(UTC).timestamp()),
                "from": {"id": sender, "is_bot": bot, "first_name": "Example sender"},
                "text": "Example text",
                "is_topic_message": topic is not None,
                "message_thread_id": topic,
            },
        }
    )


async def test_poll_receipts_confirm_only_admitted_prefix_and_reset_idle_offset(bot):

    admitted = []
    blocked = asyncio.Event()
    batches = iter(
        [
            [update(9), update(7, sender=99), update(8)],
            [update(8), update(9), update(10, topic=43), update(11, bot=True)],
            [],
        ]
    )
    fail_once = True

    async def poll(**_):
        batch = next(batches, None)
        if batch is not None:
            return batch
        blocked.set()
        await asyncio.Event().wait()

    async def admit(event, provenance, *, attachment=None):
        nonlocal fail_once
        msg_id = event.source_native_ref.native_message_id
        admitted.append(msg_id)
        assert event.source_native_ref.native_channel_id == str(CHAT)
        assert event.source_native_ref.native_thread_id == str(TOPIC)
        assert event.source_channel_id == ADDRESS
        assert provenance == "live"
        if msg_id == "8" and fail_once:
            fail_once = False
            raise RuntimeError("database temporarily unavailable")
        if msg_id == "9":
            raise DuplicateEventError(event.event_id)
        return AdmissionResult(event.event_id, True, provenance, "pending")

    bot.get_updates.side_effect = poll
    adapter = TelegramAdapter(
        TelegramConfig("telegram_bridge", (ADDRESS,), "example-secret")
    )
    await adapter.start(context(admit_inbound=admit))
    try:
        assert bot.get_updates.await_count == 1
        assert (await adapter.health_check()).health == "healthy"
        async with asyncio.timeout(4):
            await blocked.wait()
        assert admitted == ["8", "8", "9"]
        requests = bot.get_updates.await_args_list
        assert [call.kwargs["offset"] for call in requests] == [None, 8, 12, None]
        assert all(call.kwargs["allowed_updates"] == ["message"] for call in requests)
        assert all(
            call.kwargs["request_timeout"] > call.kwargs["timeout"] for call in requests
        )
        assert (await adapter.health_check()).health == "healthy"
    finally:
        await adapter.stop()
    bot.session.close.assert_awaited_once()


async def test_webhook_is_left_intact_and_sdk_errors_are_redacted(bot):
    bot.get_webhook_info.return_value = SimpleNamespace(
        url="https://example.org/private-token"
    )
    adapter = TelegramAdapter(
        TelegramConfig("telegram_bridge", (ADDRESS,), "example-secret")
    )
    with pytest.raises(RuntimeError, match="no configured webhook") as error:
        await adapter.start(context(admit_inbound=AsyncMock()))
    assert "private-token" not in str(error.value)
    assert error.value.__suppress_context__
    bot.get_updates.assert_not_called()
    bot.session.close.assert_awaited_once()


async def test_topic_handoff_and_send_errors(bot):
    from aiogram.exceptions import (
        TelegramMigrateToChat,
        TelegramNetworkError,
        TelegramRetryAfter,
    )
    from aiogram.methods import SendMessage

    async def blocked_poll(*, timeout, **_):
        if timeout == 1:
            return []
        await asyncio.Event().wait()

    bot.get_updates.side_effect = blocked_poll
    bot.send_message.return_value = update(101).message
    adapter = TelegramAdapter(
        TelegramConfig("telegram_bridge", (ADDRESS,), "example-secret")
    )
    await adapter.start(context(admit_inbound=AsyncMock()))
    result = RenderingResult(
        "source", "telegram_bridge", ADDRESS, {"text": "https://example.org"}
    )
    try:
        handoff = await adapter.deliver(result)
        assert handoff.native_message_id == "101"
        assert handoff.native_channel_id == str(CHAT)
        assert handoff.native_thread_id == str(TOPIC)
        assert handoff.confirmation_level == "remote_service"
        call = bot.send_message.await_args
        assert call.args == (CHAT, "https://example.org")
        assert call.kwargs["message_thread_id"] == TOPIC
        assert call.kwargs["parse_mode"] is None
        assert call.kwargs["link_preview_options"].is_disabled is True
        with pytest.raises(AdapterPermanentError, match="allowed chat or topic"):
            await adapter.deliver(
                RenderingResult("source", "telegram_bridge", str(CHAT), {"text": "x"})
            )

        method = SendMessage(chat_id=CHAT, text="hello")
        bot.send_message.side_effect = TelegramRetryAfter(method, "example-secret", 11)
        with pytest.raises(AdapterSendError) as error:
            await adapter.deliver(result)
        assert error.value.transient
        assert error.value.retry_after_seconds == 11
        assert "example-secret" not in str(error.value)

        bot.send_message.side_effect = TelegramMigrateToChat(
            method, "example-secret", -1009876543210
        )
        with pytest.raises(AdapterPermanentError, match="-1009876543210"):
            await adapter.deliver(result)

        bot.send_message.side_effect = TelegramNetworkError(
            method, "https://example.org/example-secret"
        )
        with pytest.raises(
            AdapterPermanentError, match="acceptance is unknown"
        ) as unknown:
            await adapter.deliver(result)
        assert unknown.value.__suppress_context__
        assert "example-secret" not in str(unknown.value)
    finally:
        await adapter.stop()


async def test_competing_poller_surfaces_actionable_health(bot, caplog):
    from aiogram.exceptions import TelegramConflictError
    from aiogram.methods import GetUpdates

    bot.get_updates.side_effect = [
        [],
        TelegramConflictError(GetUpdates(), "example-secret"),
    ]
    adapter = TelegramAdapter(
        TelegramConfig("telegram_bridge", (ADDRESS,), "example-secret")
    )
    await adapter.start(context(admit_inbound=AsyncMock()))
    try:
        async with asyncio.timeout(1):
            await adapter._session._worker
        assert (await adapter.health_check()).health == "failed"
        assert "one consumer per bot token" in caplog.text
        assert "example-secret" not in caplog.text
    finally:
        await adapter.stop()
