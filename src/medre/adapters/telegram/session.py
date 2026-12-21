"""Telegram Bot API boundary and ordered long-poll ownership."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import NamedTuple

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
from aiogram.types import (
    BufferedInputFile,
    LinkPreviewOptions,
    Message,
    ReactionTypeEmoji,
    ReplyParameters,
    Update,
)
from aiogram.utils.token import TokenValidationError
from medre.core.contracts import AdapterPermanentError, AdapterSendError

from .adapter import AttachmentFetchRefused, topic_id
from .config import CONFLICT, REPLY_FALLBACK_TEMPLATE

POLL_SECONDS = 20
START_POLL_SECONDS = 1
REQUEST_TIMEOUT = POLL_SECONDS + 5
START_TIMEOUT = 15
SEND_TIMEOUT = 8
MAX_RETRY_DELAY = 60.0
SUPPORTED_CHATS = {"private", "group", "supergroup"}
DOWNLOAD_CHUNK_BYTES = 65_536
# The one definitive Telegram refusal for a reply target that no longer
# exists; every other Bad Request is unrelated and stays terminal.
REPLY_TARGET_MISSING = "message to be replied not found"
# The one definitive Telegram refusal for a file above the Bot API's
# 20 MB getFile download ceiling.
FILE_TOO_BIG = "file is too big"
# Telegram's sendPhoto accepts at most 10 MB photos whose width and
# height sum to at most 10000 pixels at a width/height ratio between
# 1/20 and 20; sendDocument accepts 50 MB and preserves the bytes
# exactly, so retained images outside the photo limits travel as
# documents — as do images whose dimensions the source never declared.
PHOTO_MAX_BYTES = 10 * 1024 * 1024
PHOTO_MAX_DIMENSION_SUM = 10_000
PHOTO_MAX_RATIO = 20


def _photo_eligible(descriptor, data: bytes) -> bool:
    """Whether an image fits Telegram's sendPhoto size and dimension limits.

    Both dimensions must be declared and within the geometry bounds;
    absent or degenerate dimensions cannot prove the image fits the
    photo geometry, so it travels as a document, which preserves the
    bytes exactly and has no geometry bounds.
    """
    if len(data) > PHOTO_MAX_BYTES:
        return False
    width, height = descriptor.width, descriptor.height
    if not width or not height:
        return False
    if width + height > PHOTO_MAX_DIMENSION_SUM:
        return False
    return max(width, height) / min(width, height) <= PHOTO_MAX_RATIO


def carries_media(message: Message) -> bool:
    """Whether the message carries a decodable primary media item.

    A message with media has no ``text`` body — media captions ride the
    ``caption`` field — so the plain-text gate would drop every file
    message. Unsupported media (stickers, dice, service items) still
    carries none of these fields and stays out of ingress.
    """
    return bool(
        message.animation
        or message.photo
        or message.video
        or message.audio
        or message.voice
        or message.video_note
        or message.document
    )


def startup_reason(exc: Exception) -> str:
    if isinstance(exc, (TokenValidationError, TelegramUnauthorizedError)):
        return "Telegram rejected the bot token; check the configured credential"
    if isinstance(exc, (TelegramConflictError, PollConflict)):
        return CONFLICT
    return "Telegram bot verification did not complete"


class PollConflict(RuntimeError):
    """Polling would conflict with an active webhook."""


class SendOutcome(NamedTuple):
    """One accepted Telegram send plus whether the reply degraded inline.

    ``reply_degraded`` marks the message that was planned as a native
    reply but delivered as a standalone post after Telegram refused the
    missing target; the handoff metadata carries that fact.
    """

    message: Message
    reply_degraded: bool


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

    async def start(self, on_update: Callable[[Update], Awaitable[None]]) -> None:
        async with asyncio.timeout(START_TIMEOUT):
            me = await self.bot.get_me(request_timeout=START_TIMEOUT)
            webhook = await self.bot.get_webhook_info(request_timeout=START_TIMEOUT)
            if webhook.url:
                raise PollConflict(CONFLICT)
            initial = await self._get_updates(None, timeout=START_POLL_SECONDS)
        self._self_id = me.id
        self.healthy = True
        self._worker = asyncio.create_task(
            self._poll(on_update, initial), name="telegram-get-updates"
        )

    async def _get_updates(self, offset: int | None, *, timeout: int) -> list[Update]:
        return await self.bot.get_updates(
            offset=offset,
            timeout=timeout,
            request_timeout=REQUEST_TIMEOUT,
            # Messages, their edits, and user reactions are the update types
            # the adapter decodes; everything else stays unsubscribed.
            allowed_updates=["message", "edited_message", "message_reaction"],
        )

    async def _poll(
        self, on_update: Callable[[Update], Awaitable[None]], initial: list[Update]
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
                    await self._admit_update(update, on_update)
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
        self, update: Update, on_update: Callable[[Update], Awaitable[None]]
    ) -> None:
        # Edited messages carry the same message shape and gates as fresh
        # messages; the caller distinguishes the two by update type.
        message = (
            update.message if update.message is not None else update.edited_message
        )
        if (
            message is not None
            and message.chat.type in SUPPORTED_CHATS
            and (message.text or message.caption or carries_media(message))
            and message.from_user is not None
            and not message.from_user.is_bot
            and message.from_user.id != self._self_id
            and (not message.is_topic_message or topic_id(message) is not None)
        ):
            await on_update(update)
        elif update.message_reaction is not None:
            reaction = update.message_reaction
            if reaction.chat.type in SUPPORTED_CHATS and (
                reaction.user is not None or reaction.actor_chat is not None
            ):
                await on_update(update)

    async def close(self) -> None:
        try:
            if self._worker is not None:
                self._worker.cancel()
                await asyncio.gather(self._worker, return_exceptions=True)
        finally:
            self.healthy = False
            await self.bot.session.close()

    async def fetch_attachment(
        self,
        file_id: str,
        *,
        max_bytes: int,
        timeout_seconds: float,
    ) -> bytes:
        """Download one bot-received file, bounded to *max_bytes*.

        The Bot API hands out file metadata through ``getFile`` (with its
        20 MB server-side download ceiling) and the bytes through a
        short-lived ``file_path`` URL. Telegram supplies no content
        checksum, so the decode verifies by streaming that URL in bounded
        chunks — an accumulation past the cap refuses before the bytes
        can be returned or hashed, and the caller's digest over the
        verified bytes completes the verification route. A refused fetch
        raises :class:`AttachmentFetchRefused` with the canonical
        unavailable reason; transport-level failures propagate so the
        poll loop's own backoff owns the retry.
        """
        budget = max(1, int(timeout_seconds))
        try:
            file = await self.bot.get_file(file_id, request_timeout=budget)
            if file.file_path is None:
                raise AttachmentFetchRefused("malformed_source")
            url = self.bot.session.api.file_url(self.bot.token, file.file_path)
            buffer = bytearray()
            async for chunk in self.bot.session.stream_content(
                url=url,
                timeout=budget,
                chunk_size=DOWNLOAD_CHUNK_BYTES,
                raise_for_status=True,
            ):
                buffer.extend(chunk)
                if len(buffer) > max_bytes:
                    raise AttachmentFetchRefused("oversized")
            return bytes(buffer)
        except TelegramBadRequest as exc:
            if FILE_TOO_BIG in str(exc).lower():
                raise AttachmentFetchRefused("oversized") from None
            raise AttachmentFetchRefused("content_missing") from None

    def _reply_parameters(
        self, chat: int, reply_message_id: int | None, topic: int | None
    ) -> ReplyParameters | None:
        if reply_message_id is None:
            return None
        return ReplyParameters(
            chat_id=chat,
            message_id=reply_message_id,
            allow_sending_without_reply=False if topic is None else None,
        )

    async def send_attachment(
        self,
        chat: int,
        topic: int | None,
        descriptor,
        data: bytes,
        caption: str,
        reply_message_id: int | None = None,
        reply_fallback_text: str | None = None,
        *,
        timeout_seconds: float,
    ) -> SendOutcome:
        """Upload one retained attachment as a photo or document.

        Images within Telegram's photo limits travel through
        ``sendPhoto``; every other descriptor kind — and images outside
        the photo size or dimension bounds, or without declared
        dimensions — travels through ``sendDocument``, which preserves
        the bytes exactly and carries the source filename. The caption
        rides the media call's own caption field (0-1024 characters,
        enforced by the shared delivery gate), replies bind with the
        same chat-scoped ``ReplyParameters`` as text sends, and a
        deleted reply target
        degrades to one standalone re-send that composes the budgeted
        ``reply_fallback_text`` into the caption in the renderer's
        inline ``[replying to: ...]`` shape so the delivered media
        keeps the reply context; any other refusal stays terminal, and
        the outcome marks the re-send as ``reply_degraded``.

        The caller owns the transfer deadline (the attachment policy
        snapshot); *timeout_seconds* bounds the SDK call itself. Send
        animations stay out: no canonical descriptor kind distinguishes
        an animation from a video, and a plain video would be
        misrepresented on the wire.
        """
        filename = descriptor.filename or (
            "image.jpg" if descriptor.kind == "image" else "attachment"
        )
        upload = BufferedInputFile(data, filename=filename)
        request_timeout = max(1, int(timeout_seconds))

        async def wire(
            reply_parameters: ReplyParameters | None, caption_text: str
        ) -> Message:
            if descriptor.kind == "image" and _photo_eligible(descriptor, data):
                return await self.bot.send_photo(
                    chat,
                    upload,
                    caption=caption_text or None,
                    message_thread_id=topic,
                    parse_mode=None,
                    reply_parameters=reply_parameters,
                    request_timeout=request_timeout,
                )
            return await self.bot.send_document(
                chat,
                upload,
                caption=caption_text or None,
                message_thread_id=topic,
                parse_mode=None,
                reply_parameters=reply_parameters,
                request_timeout=request_timeout,
            )

        reply_parameters = self._reply_parameters(chat, reply_message_id, topic)
        reply_degraded = False
        try:
            try:
                message = await wire(reply_parameters, caption)
            except TelegramBadRequest as exc:
                if reply_parameters is None or REPLY_TARGET_MISSING not in str(exc):
                    raise
                reply_degraded = True
                # The deleted target refused the reply; re-send the
                # attachment standalone once, composing the budgeted
                # reply fallback into the caption so the delivered media
                # keeps the reply context. The renderer emits "" when
                # the quote budget is 0 and the delivery gate passes the
                # empty string through: only an absent fallback skips
                # the wrapper.
                degraded_caption = (
                    REPLY_FALLBACK_TEMPLATE.format(
                        quote=reply_fallback_text, text=caption
                    )
                    if reply_fallback_text is not None
                    else caption
                )
                message = await wire(None, degraded_caption)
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
                "Telegram rejected the attachment; check bot access, the chat "
                "or topic ID, and the caption"
            ) from None
        except Exception:
            raise AdapterPermanentError(
                "Telegram attachment acceptance is unknown; inspect the chat before replay"
            ) from None
        return SendOutcome(message, reply_degraded)

    async def send(
        self,
        chat: int,
        topic: int | None,
        text: str,
        reply_message_id: int | None = None,
        reply_fallback_text: str | None = None,
    ) -> SendOutcome:
        """Send one plain-text message, optionally as a native reply.

        The reply target is pinned to the destination chat explicitly:
        Telegram replies resolve within one chat, and forum topics share
        that chat-scoped message ID space, so ``ReplyParameters`` carries
        both the chat and the message ID while ``message_thread_id`` keeps
        the topic scope of the outgoing message itself.

        Every scope sends without ``allow_sending_without_reply``: a
        deleted target must refuse rather than deliver silently, so the
        reply context is never lost without a record. The one definitive
        reply-target-missing refusal is re-sent once without
        ``reply_parameters``, prefixing the carried budgeted
        ``reply_fallback_text`` in the renderer's inline
        ``[replying to: ...]`` shape so the delivered text keeps the
        reply context; any other refusal stays terminal, and the
        outcome marks the re-send as ``reply_degraded``. The
        forum-topic API treats the flag as always false, so topics and
        ordinary chats take the same path.
        """
        reply_parameters = self._reply_parameters(chat, reply_message_id, topic)
        reply_degraded = False
        try:
            async with asyncio.timeout(SEND_TIMEOUT):
                try:
                    message = await self._send_once(chat, topic, text, reply_parameters)
                except TelegramBadRequest as exc:
                    if reply_parameters is None or REPLY_TARGET_MISSING not in str(exc):
                        raise
                    reply_degraded = True
                    # The deleted target refused the reply; deliver the
                    # message standalone once, inlining the budgeted reply
                    # fallback so the delivered text keeps the reply
                    # context.
                    degraded_text = (
                        REPLY_FALLBACK_TEMPLATE.format(
                            quote=reply_fallback_text, text=text
                        )
                        # The renderer emits "" when the quote budget is 0
                        # after reserving the wrapper, and the adapter
                        # passes the empty string through: only an absent
                        # fallback skips the wrapper.
                        if reply_fallback_text is not None
                        else text
                    )
                    message = await self._send_once(chat, topic, degraded_text, None)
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
        return SendOutcome(message, reply_degraded)

    async def set_reaction(self, chat: int, message_id: int, emoji: str) -> None:
        """Set the relay account's single emoji reaction on one message.

        Bots carry at most one reaction per message, so the canonical key is
        the entire desired state and any prior relay reaction on the target is
        replaced. The call is idempotent for the same key, which keeps a
        cancelled attempt safe to replay. Telegram validates the emoji against
        the chat's dynamic allowed-reaction list; every refusal stays terminal
        with sanitized text — a refused reaction never degrades into posted
        text noise.
        """
        try:
            async with asyncio.timeout(SEND_TIMEOUT):
                await self.bot.set_message_reaction(
                    chat,
                    message_id,
                    reaction=[ReactionTypeEmoji(emoji=emoji)],
                    request_timeout=SEND_TIMEOUT,
                )
        except TelegramRetryAfter as exc:
            raise AdapterSendError(
                "Telegram requested a retry delay", retry_after_seconds=exc.retry_after
            ) from None
        except (
            TelegramBadRequest,
            TelegramForbiddenError,
            TelegramNotFound,
            TelegramUnauthorizedError,
        ):
            raise AdapterPermanentError(
                "Telegram rejected the reaction; check bot access, the target "
                "message, and the chat's allowed reactions"
            ) from None
        except Exception:
            raise AdapterPermanentError(
                "Telegram reaction acceptance is unknown"
            ) from None

    async def send_typing(self, chat: int, topic: int | None) -> None:
        """Show the transient composing indicator as one chat action.

        The indicator expires on its own after about five seconds or when the
        bot's next message lands, and Telegram offers no explicit stop, so a
        clear update never crosses the wire. Refusals are sanitized and
        terminal: the runtime counts typing failures without surface noise.
        """
        try:
            async with asyncio.timeout(SEND_TIMEOUT):
                await self.bot.send_chat_action(
                    chat,
                    "typing",
                    message_thread_id=topic,
                    request_timeout=SEND_TIMEOUT,
                )
        except TelegramRetryAfter as exc:
            raise AdapterSendError(
                "Telegram requested a retry delay", retry_after_seconds=exc.retry_after
            ) from None
        except (
            TelegramBadRequest,
            TelegramForbiddenError,
            TelegramNotFound,
            TelegramUnauthorizedError,
        ):
            raise AdapterPermanentError(
                "Telegram rejected the typing indicator; check bot access and the chat or topic ID"
            ) from None
        except Exception:
            raise AdapterPermanentError(
                "Telegram typing acceptance is unknown"
            ) from None

    async def _send_once(
        self,
        chat: int,
        topic: int | None,
        text: str,
        reply_parameters: ReplyParameters | None,
    ) -> Message:
        return await self.bot.send_message(
            chat,
            text,
            message_thread_id=topic,
            parse_mode=None,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
            reply_parameters=reply_parameters,
            request_timeout=SEND_TIMEOUT,
        )
