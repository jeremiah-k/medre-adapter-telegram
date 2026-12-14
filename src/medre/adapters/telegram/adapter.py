"""Telegram plain-text ingress and delivery."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from medre.core.contracts import (
    AdapterContext,
    AdapterContract,
    AdapterHandoffResult,
    AdapterInfo,
    AdapterPermanentError,
    AdapterRole,
    AdapterSendError,
    DuplicateEventError,
)
from medre.core.contracts.delivery import DeferredHandoffFailed

from .config import TelegramConfig, parse_address
from .events import message_event
from .profile import CAPABILITIES, VERSION

if TYPE_CHECKING:
    from aiogram.types import Message
    from medre.core.rendering.renderer import RenderingResult

    from .session import TelegramSession


class TelegramAdapter(AdapterContract):
    platform = "telegram"
    role = AdapterRole.PRESENTATION
    _event_timestamp_granularity_us = 1_000_000

    def __init__(self, config: TelegramConfig) -> None:
        super().__init__()
        self._config = config.validate()
        self.adapter_id = config.adapter_id
        self._capabilities = CAPABILITIES
        self.ctx: AdapterContext | None = None
        self._session: TelegramSession | None = None
        self._accepting = False

    async def start(self, ctx: AdapterContext) -> None:
        from .session import TelegramSession, startup_reason

        if self._session is not None:
            raise RuntimeError("Telegram session is already started")
        if not self._config.bot_token:
            raise ValueError("Telegram bot_token is required")
        if ctx.admit_inbound is None:
            raise RuntimeError("Telegram requires MEDRE durable ingress")
        self.ctx = ctx
        self._mark_started(ctx)
        self._accepting = True
        try:
            self._session = TelegramSession(self._config.bot_token, ctx.logger)
            await self._session.start(self._on_message)
        except (Exception, asyncio.CancelledError) as exc:
            try:
                await self.stop(5)
            except Exception:
                ctx.logger.warning("Telegram startup resources did not close cleanly")
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise RuntimeError(startup_reason(exc)) from None

    async def _on_message(self, message: Message) -> None:
        from .session import topic_id

        # This callback controls acknowledgment. An interrupted lifecycle
        # must leave the update pending unless admission already completed.
        if not self._accepting:
            raise RuntimeError("Telegram ingress is stopping")
        topic = topic_id(message)
        chat = str(message.chat.id)
        thread = str(topic) if topic is not None else None
        address = chat if thread is None else f"{chat}/{thread}"
        sender = message.from_user
        if (
            address not in self._config.chat_allowlist
            or sender is None
            or not message.text
        ):
            return
        event = message_event(
            self.adapter_id,
            chat_id=chat,
            thread_id=thread,
            message_id=str(message.message_id),
            text=message.text,
            timestamp=message.date,
            author_id=str(sender.id),
            author_name=sender.full_name,
        )
        provenance = "recovered" if self._is_stale_event(event) else "live"
        try:
            await self.admit_inbound(event, provenance)
        except DuplicateEventError:
            pass

    async def stop(self, timeout: float = 5.0) -> None:
        self._accepting = False
        try:
            async with asyncio.timeout(timeout):
                if self._session is not None:
                    await self._session.close()
                    self._session = None
        except Exception:
            raise RuntimeError("Telegram session did not close cleanly") from None
        finally:
            self.ctx = None

    def startup_info(self) -> dict[str, object]:
        """Report held bot identity and configured scope without SDK calls."""
        facts: dict[str, object] = {
            "allowed_chats_and_topics": len(self._config.chat_allowlist)
        }
        session = self._session
        if self._accepting and session is not None and session.bot_id is not None:
            facts = {"bot_id": str(session.bot_id), **facts}
        return facts

    async def health_check(self) -> AdapterInfo:
        if not self._accepting or self._session is None:
            health = "unknown"
        elif self._session.failed:
            health = "failed"
        elif self._session.healthy:
            health = "healthy"
        else:
            health = "degraded"
        return AdapterInfo(
            self.adapter_id, self.platform, self.role, VERSION, CAPABILITIES, health
        )

    async def deliver(self, result: RenderingResult) -> AdapterHandoffResult:
        from .session import topic_id

        if result.target_channel not in self._config.chat_allowlist:
            raise AdapterPermanentError(
                "Telegram destination must be an allowed chat or topic"
            )
        chat, topic = parse_address(result.target_channel)
        text = result.payload.get("text")
        limit = CAPABILITIES.max_text_chars
        if (
            not isinstance(text, str)
            or not text.strip()
            or (limit and len(text) > limit)
        ):
            raise AdapterPermanentError(
                "Telegram requires one nonempty text message of at most 4096 characters"
            )
        if self._session is None or not self._accepting:
            raise AdapterSendError("Telegram session is unavailable")
        provenance = result.attempt_provenance
        ctx = self.ctx
        sink = ctx.report_delivery_feedback if ctx is not None else None
        try:
            message = await self._session.send(chat, topic, text)
        except asyncio.CancelledError:
            # The service may have accepted the request before cancellation.
            # Core accepts exact-attempt terminal feedback while in_progress.
            if provenance is not None and sink is not None:
                try:
                    async with asyncio.timeout(1.0):
                        acknowledged = await sink(
                            DeferredHandoffFailed(
                                attempt_provenance=provenance,
                                outcome="permanent_failed",
                                error="Telegram send acceptance is unknown after cancellation; inspect before replay",
                            )
                        )
                    if acknowledged != "committed" and ctx is not None:
                        ctx.logger.warning(
                            "Telegram cancelled-send checkpoint was not confirmed"
                        )
                except Exception:
                    if ctx is not None:
                        ctx.logger.warning("Telegram cancelled-send checkpoint failed")
            raise
        if (
            message.chat.id != chat
            or topic_id(message) != topic
            or message.message_id <= 0
        ):
            raise AdapterPermanentError(
                "Telegram response did not confirm the requested chat or topic; inspect the chat before replay"
            )
        return AdapterHandoffResult(
            native_message_id=str(message.message_id),
            native_channel_id=str(chat),
            native_thread_id=str(topic) if topic is not None else None,
            confirmation_level="remote_service",
        )
