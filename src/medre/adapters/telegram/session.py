"""Telegram Bot API boundary and ordered long-poll ownership."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramConflictError,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.types import LinkPreviewOptions, Message, ReplyParameters, Update
from aiogram.utils.token import TokenValidationError
from medre.core.contracts import AdapterPermanentError, AdapterSendError

from .config import CONFLICT

POLL_SECONDS = 20
START_POLL_SECONDS = 1
REQUEST_TIMEOUT = POLL_SECONDS + 5
START_TIMEOUT = 15
SEND_TIMEOUT = 8
MAX_RETRY_DELAY = 60.0
SUPPORTED_CHATS = {"private", "group", "supergroup"}


def topic_id(message: Message) -> int | None:
    return message.message_thread_id if message.is_topic_message else None


def startup_reason(exc: Exception) -> str:
    if isinstance(exc, (TokenValidationError, TelegramUnauthorizedError)):
        return "Telegram rejected the bot token; check the configured credential"
    if isinstance(exc, (TelegramConflictError, PollConflict)):
        return CONFLICT
    return "Telegram bot verification did not complete"


class PollConflict(RuntimeError):
    """Polling would conflict with an active webhook."""


class TelegramSession:
    def __init__(self, token: str, logger: logging.Logger) -> None:
        self.bot = Bot(token)
        self._log = logger
        self._self_id: int | None = None
        self._worker: asyncio.Task[None] | None = None
        self.healthy = False
        self.failed = False

    @property
    def bot_id(self) -> int | None:
        """The public identity observed during startup, never from the token."""
        return self._self_id

    async def start(self, on_message: Callable[[Message], Awaitable[None]]) -> None:
        async with asyncio.timeout(START_TIMEOUT):
            me = await self.bot.get_me(request_timeout=START_TIMEOUT)
            webhook = await self.bot.get_webhook_info(request_timeout=START_TIMEOUT)
            if webhook.url:
                raise PollConflict(CONFLICT)
            initial = await self._get_updates(None, timeout=START_POLL_SECONDS)
        self._self_id = me.id
        self.healthy = True
        self._worker = asyncio.create_task(
            self._poll(on_message, initial), name="telegram-get-updates"
        )

    async def _get_updates(self, offset: int | None, *, timeout: int) -> list[Update]:
        return await self.bot.get_updates(
            offset=offset,
            timeout=timeout,
            request_timeout=REQUEST_TIMEOUT,
            allowed_updates=["message"],
        )

    async def _poll(
        self, on_message: Callable[[Message], Awaitable[None]], initial: list[Update]
    ) -> None:
        pending: list[Update] | None = initial
        offset: int | None = None
        backoff = 1.0
        while True:
            try:
                updates = (
                    await self._get_updates(offset, timeout=POLL_SECONDS)
                    if pending is None
                    else pending
                )
                pending = None
                # This response confirms the prefix requested by offset. Clear
                # it after an empty response so an idle bot can accept a fresh
                # random update ID after Telegram resets the sequence.
                offset = None
                for update in sorted(updates, key=lambda item: item.update_id):
                    await self._admit_update(update, on_message)
                    offset = update.update_id + 1
            except (
                TelegramConflictError,
                TelegramUnauthorizedError,
                TelegramForbiddenError,
            ) as exc:
                reason = (
                    CONFLICT
                    if isinstance(exc, TelegramConflictError)
                    else "Telegram polling lost bot authorization; check the configured credential"
                )
                self._log.warning("%s", reason)
                self.failed = True
                self.healthy = False
                return
            except TelegramRetryAfter as exc:
                self.healthy = False
                await asyncio.sleep(max(backoff, exc.retry_after))
            except Exception:
                # The admission callback and SDK can fail with transport or
                # storage errors. Neither exception is safe to pass to logging.
                if self.healthy:
                    self._log.warning(
                        "Telegram polling or durable admission interrupted"
                    )
                self.healthy = False
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, MAX_RETRY_DELAY)
            else:
                self.healthy = True
                backoff = 1.0

    async def _admit_update(
        self, update: Update, on_message: Callable[[Message], Awaitable[None]]
    ) -> None:
        message = update.message
        if (
            message is not None
            and message.chat.type in SUPPORTED_CHATS
            and message.text
            and message.from_user is not None
            and not message.from_user.is_bot
            and message.from_user.id != self._self_id
            and (not message.is_topic_message or topic_id(message) is not None)
        ):
            await on_message(message)

    async def close(self) -> None:
        try:
            if self._worker is not None:
                self._worker.cancel()
                await asyncio.gather(self._worker, return_exceptions=True)
        finally:
            self.healthy = False
            await self.bot.session.close()

    async def send(
        self,
        chat: int,
        topic: int | None,
        text: str,
        reply_message_id: int | None = None,
    ) -> Message:
        """Send one plain-text message, optionally as a native reply.

        The reply target is pinned to the destination chat explicitly:
        Telegram replies resolve within one chat, and forum topics share
        that chat-scoped message ID space, so ``ReplyParameters`` carries
        both the chat and the message ID while ``message_thread_id`` keeps
        the topic scope of the outgoing message itself.
        """
        reply_parameters = (
            ReplyParameters(chat_id=chat, message_id=reply_message_id)
            if reply_message_id is not None
            else None
        )
        try:
            async with asyncio.timeout(SEND_TIMEOUT):
                return await self.bot.send_message(
                    chat,
                    text,
                    message_thread_id=topic,
                    parse_mode=None,
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                    reply_parameters=reply_parameters,
                    request_timeout=SEND_TIMEOUT,
                )
        except TelegramRetryAfter as exc:
            raise AdapterSendError(
                "Telegram requested a retry delay", retry_after_seconds=exc.retry_after
            ) from None
        except TelegramMigrateToChat as exc:
            raise AdapterPermanentError(
                f"Telegram group migrated; update the configured chat ID to {exc.migrate_to_chat_id}"
            ) from None
        except (
            TelegramBadRequest,
            TelegramForbiddenError,
            TelegramNotFound,
            TelegramUnauthorizedError,
        ):
            raise AdapterPermanentError(
                "Telegram rejected the message; check bot access and the chat or topic ID"
            ) from None
        except Exception:
            raise AdapterPermanentError(
                "Telegram send acceptance is unknown; inspect the chat before replay"
            ) from None
