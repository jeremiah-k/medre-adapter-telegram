"""Telegram plain-text ingress and delivery."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime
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
from medre.core.events.canonical import NativeRef

from .config import (
    REPLY_FALLBACK_TEMPLATE,
    TelegramConfig,
    parse_address,
    parse_message_id,
    parse_reaction_emoji,
)
from .events import edit_event, message_event, reaction_event
from .profile import CAPABILITIES, VERSION

_REPLY_PAYLOAD_KEYS = frozenset({"text", "reply_native_ref", "reply_fallback_text"})
_REACTION_PAYLOAD_KEYS = frozenset({"reaction_native_ref", "reaction_emoji"})
# One typing chat action holds the composing indicator for about five
# seconds and Telegram exposes no explicit stop, so the action fires only
# while the lease bound covers the indicator's own lifetime.
TYPING_ACTION_SECONDS = 5.0


def native_reaction(payload: Mapping[str, object]) -> tuple[int, str] | None:
    """Read one native reaction target and emoji from a payload, fail closed.

    The real adapter and the fake share this gate. A reaction payload is
    exactly ``reaction_native_ref`` plus ``reaction_emoji`` and never carries
    message text: a canonical reaction event has no body, so the reaction is
    the whole artifact. Any foreign key, partial pair, mixed text-plus-reaction
    payload, malformed native ID, or non-representable emoji key is a
    permanent payload error, never a silent degradation.
    """
    foreign = payload.keys() - (_REPLY_PAYLOAD_KEYS | _REACTION_PAYLOAD_KEYS)
    if foreign:
        raise AdapterPermanentError(
            f"Telegram payload carries unexpected keys: {', '.join(sorted(foreign))}"
        )
    if not payload.keys() & _REACTION_PAYLOAD_KEYS:
        return None
    if payload.keys() != _REACTION_PAYLOAD_KEYS:
        raise AdapterPermanentError(
            "Telegram reaction payload requires exactly the reaction_native_ref "
            "and reaction_emoji pair with no message text"
        )
    native_ref = payload["reaction_native_ref"]
    emoji = payload["reaction_emoji"]
    if not isinstance(native_ref, str) or not isinstance(emoji, str):
        raise AdapterPermanentError(
            "Telegram reaction payload requires the string reaction_native_ref "
            "and reaction_emoji pair"
        )
    try:
        reaction_message_id = parse_message_id(native_ref)
    except ValueError:
        raise AdapterPermanentError(
            "Telegram reaction_native_ref must be a positive decimal Telegram message ID"
        ) from None
    try:
        parse_reaction_emoji(emoji)
    except ValueError:
        raise AdapterPermanentError(
            "Telegram reaction_emoji must be a bounded emoji key without "
            "control characters"
        ) from None
    return reaction_message_id, emoji


def native_reply_id(payload: Mapping[str, object]) -> int | None:
    """Read the native reply target from a rendered payload, fail closed.

    The real adapter and the fake share this gate: only the exact rendered
    payload keys are accepted, the reply pair (``reply_native_ref`` plus
    ``reply_fallback_text``) is all-or-nothing, and the native reference must
    be a canonical positive decimal Telegram message ID. Any foreign key or
    malformed pair is a permanent payload error, never a silent degradation.
    """
    foreign = payload.keys() - _REPLY_PAYLOAD_KEYS
    if foreign:
        raise AdapterPermanentError(
            f"Telegram payload carries unexpected keys: {', '.join(sorted(foreign))}"
        )
    native_ref = payload.get("reply_native_ref")
    fallback_text = payload.get("reply_fallback_text")
    if native_ref is None and fallback_text is None:
        return None
    if not isinstance(native_ref, str) or not isinstance(fallback_text, str):
        raise AdapterPermanentError(
            "Telegram reply payload requires the string reply_native_ref and "
            "reply_fallback_text pair"
        )
    try:
        return parse_message_id(native_ref)
    except ValueError:
        raise AdapterPermanentError(
            "Telegram reply_native_ref must be a positive decimal Telegram message ID"
        ) from None


def delivery_destination(
    result: RenderingResult, chat_allowlist: tuple[str, ...]
) -> tuple[int, int | None]:
    """Resolve one rendered delivery target against the configured scope.

    The real adapter and the fake share this gate: the exact target address
    must be a configured chat or topic, like the adapter-start address
    checks. An unconfigured or absent destination is a permanent routing
    error, never a silently misrouted send.
    """
    if result.target_channel not in chat_allowlist:
        raise AdapterPermanentError(
            "Telegram destination must be an allowed chat or topic"
        )
    return parse_address(result.target_channel)


def delivery_text(result: RenderingResult) -> str:
    """Read the one message body the wire call would carry, fail closed.

    The real adapter and the fake share this gate: a text delivery is
    exactly one nonempty body of at most ``CAPABILITIES.max_text_chars``
    characters. An empty, whitespace, or oversized body is a permanent
    rendering error, never a silent truncation.
    """
    text = result.payload.get("text")
    limit = CAPABILITIES.max_text_chars
    if not isinstance(text, str) or not text.strip() or (limit and len(text) > limit):
        raise AdapterPermanentError(
            "Telegram requires one nonempty text message of at most 4096 characters"
        )
    return text


def delivery_reply_fallback(
    result: RenderingResult, reply_message_id: int | None, text: str
) -> str | None:
    """Read the reply fallback the wire call would carry, fail closed.

    The real adapter and the fake share this gate: a rendered reply pair's
    fallback text combined with the body through ``REPLY_FALLBACK_TEMPLATE``
    must fit within ``CAPABILITIES.max_text_chars``. An over-budget combined
    message is a permanent payload error, never a silent truncation.
    """
    fallback = result.payload.get("reply_fallback_text")
    if reply_message_id is None or not isinstance(fallback, str):
        return None
    limit = CAPABILITIES.max_text_chars
    if limit and len(REPLY_FALLBACK_TEMPLATE.format(quote=fallback, text=text)) > limit:
        raise AdapterPermanentError(
            "Telegram reply fallback and text exceed the message budget"
        )
    return fallback


if TYPE_CHECKING:
    from aiogram.types import Message, MessageReactionUpdated, Update
    from medre.core.contracts.typing import TypingUpdate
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
            await self._session.start(self._on_update)
        except (Exception, asyncio.CancelledError) as exc:
            try:
                await self.stop(5)
            except Exception:
                ctx.logger.warning("Telegram startup resources did not close cleanly")
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise RuntimeError(startup_reason(exc)) from None

    async def _on_update(self, update: Update) -> None:
        # This callback controls acknowledgment. An interrupted lifecycle
        # must leave the update pending unless admission already completed.
        if not self._accepting:
            raise RuntimeError("Telegram ingress is stopping")
        if update.edited_message is not None:
            await self._admit_edit(update.edited_message)
            return
        if update.message_reaction is not None:
            await self._admit_reaction(update.message_reaction)
            return
        message = update.message
        if message is None:
            return
        await self._admit_message(message)

    async def _admit_edit(self, message: Message) -> None:
        from .session import topic_id

        topic = topic_id(message)
        chat = str(message.chat.id)
        thread = str(topic) if topic is not None else None
        address = chat if thread is None else f"{chat}/{thread}"
        sender = message.from_user
        if (
            address not in self._config.chat_allowlist
            or sender is None
            or not message.text
            or message.edit_date is None
        ):
            return
        event = edit_event(
            self.adapter_id,
            chat_id=chat,
            thread_id=thread,
            message_id=str(message.message_id),
            text=message.text,
            # aiogram types edit_date as the raw unix epoch second.
            edited_at=datetime.fromtimestamp(message.edit_date, tz=UTC),
            author_id=str(sender.id),
            author_name=sender.full_name,
        )
        provenance = "recovered" if self._is_stale_event(event) else "live"
        try:
            await self.admit_inbound(event, provenance)
        except DuplicateEventError:
            pass

    async def _admit_reaction(self, reaction: MessageReactionUpdated) -> None:
        chat = str(reaction.chat.id)
        # A reaction update names only the chat: Telegram carries no topic
        # identity for reactions, so the target scope must be proven before
        # admission. A forum chat denies outright; a supergroup denies
        # unless is_forum is proven False (an omitted field is not proof);
        # and a chat carrying any topic-scoped allowlist entry denies even
        # alongside a bare-chat entry. The absence of a topic in the update
        # is never evidence of scope.
        if (
            reaction.chat.is_forum is True
            or (
                reaction.chat.type == "supergroup"
                and reaction.chat.is_forum is not False
            )
            or any(
                entry.startswith(f"{chat}/") for entry in self._config.chat_allowlist
            )
        ):
            return
        if chat not in self._config.chat_allowlist:
            return
        actor = reaction.user
        if actor is not None:
            actor_id, actor_name = str(actor.id), actor.full_name
        elif reaction.actor_chat is not None:
            actor_id, actor_name = (
                str(reaction.actor_chat.id),
                reaction.actor_chat.title or "",
            )
        else:
            return
        for entry in reaction.new_reaction:
            # Custom-emoji and paid reactions carry no canonical emoji key,
            # and a malformed key must not enter canonical state unvalidated.
            if entry.type != "emoji":
                continue
            try:
                emoji = parse_reaction_emoji(entry.emoji)
            except ValueError:
                continue
            event = reaction_event(
                self.adapter_id,
                chat_id=chat,
                message_id=str(reaction.message_id),
                emoji=emoji,
                timestamp=reaction.date,
                actor_id=actor_id,
                actor_name=actor_name,
            )
            provenance = "recovered" if self._is_stale_event(event) else "live"
            try:
                await self.admit_inbound(event, provenance)
            except DuplicateEventError:
                pass

    async def _admit_message(self, message: Message) -> None:
        from .session import topic_id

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
        reply: NativeRef | None = None
        external = message.external_reply
        if message.reply_to_message is not None:
            # Message IDs are chat-scoped and forum topics share that ID
            # space, so chat plus message ID names the target: same-topic
            # replies and the implicit topic-root link carry no thread.
            reply = NativeRef(
                self.adapter_id,
                chat,
                str(message.reply_to_message.message_id),
            )
        elif (
            external is not None
            and external.chat is not None
            and external.message_id is not None
            and external.message_id > 0
        ):
            # A reply to a message in another forum topic arrives as
            # external_reply, which names its target through its own chat
            # and message ID and carries no topic identity.
            reply = NativeRef(
                self.adapter_id,
                str(external.chat.id),
                str(external.message_id),
            )
        event = message_event(
            self.adapter_id,
            chat_id=chat,
            thread_id=thread,
            message_id=str(message.message_id),
            text=message.text,
            timestamp=message.date,
            author_id=str(sender.id),
            author_name=sender.full_name,
            reply=reply,
        )
        provenance = "recovered" if self._is_stale_event(event) else "live"
        try:
            await self.admit_inbound(event, provenance)
        except DuplicateEventError:
            pass

    async def send_typing(self, update: TypingUpdate) -> None:
        """Port the aggregated relay typing state to one native chat action.

        The destination must be an allowlisted chat or topic; the indicator
        itself is transient, source-claim-free state that identifies only the
        relay account. A positive lease shorter than the indicator's own
        lifetime makes no call, and a clear update makes no call either:
        Telegram's indicator expires on its own and cannot be stopped
        explicitly. The indicator's window starts when Telegram accepts the
        request and cannot be cut short, so a lease that clears early, or a
        slow acceptance, can leave the indicator visible a few seconds past
        the lease.
        """
        if (
            self._session is None
            or not self._accepting
            or update.target.adapter_id != self.adapter_id
        ):
            raise AdapterSendError("Telegram session is unavailable")
        channel = update.target.channel_id
        if channel not in self._config.chat_allowlist:
            raise AdapterPermanentError(
                "Telegram typing destination must be an allowed chat or topic"
            )
        if not update.typing:
            return
        if update.timeout_seconds < TYPING_ACTION_SECONDS:
            return
        chat, topic = parse_address(channel)
        await self._session.send_typing(chat, topic)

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

        chat, topic = delivery_destination(result, self._config.chat_allowlist)
        reaction = native_reaction(result.payload)
        reply_fallback_text = None
        text = None
        if reaction is None:
            reply_message_id = native_reply_id(result.payload)
            text = delivery_text(result)
            reply_fallback_text = delivery_reply_fallback(
                result, reply_message_id, text
            )
        else:
            reply_message_id = None
        if self._session is None or not self._accepting:
            raise AdapterSendError("Telegram session is unavailable")
        if reaction is not None:
            # The reaction replaces the relay account's single reaction on the
            # target message and is idempotent for the same key, so a cancelled
            # attempt is safe to replay without an uncertainty checkpoint. The
            # artifact creates no new native message identity, so the handoff
            # claims the chat scope only.
            reaction_message_id, emoji = reaction
            await self._session.set_reaction(chat, reaction_message_id, emoji)
            return AdapterHandoffResult(
                native_channel_id=str(chat),
                native_thread_id=None,
                confirmation_level="remote_service",
                metadata={"telegram": {"reaction_applied": True}},
            )
        provenance = result.attempt_provenance
        ctx = self.ctx
        sink = ctx.report_delivery_feedback if ctx is not None else None
        try:
            sent = await self._session.send(
                chat, topic, text, reply_message_id, reply_fallback_text
            )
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
            sent.message.chat.id != chat
            or topic_id(sent.message) != topic
            or sent.message.message_id <= 0
        ):
            raise AdapterPermanentError(
                "Telegram response did not confirm the requested chat or topic; inspect the chat before replay"
            )
        return AdapterHandoffResult(
            native_message_id=str(sent.message.message_id),
            native_channel_id=str(chat),
            native_thread_id=str(topic) if topic is not None else None,
            confirmation_level="remote_service",
            metadata=(
                {"telegram": {"reply_degraded": True}} if sent.reply_degraded else {}
            ),
        )
