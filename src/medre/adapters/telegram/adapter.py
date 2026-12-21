"""Telegram plain-text ingress and delivery."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Mapping
from datetime import UTC, datetime
from hashlib import sha256
from typing import TYPE_CHECKING, Any, NamedTuple, cast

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
from medre.core.events import EventMetadata, NativeMetadata
from medre.core.events.attachments import (
    AttachmentDescriptor,
    AttachmentDescriptorError,
)
from medre.core.events.canonical import NativeRef
from medre.core.ingress.content import (
    AttachmentContentUnavailableError,
    AttachmentPolicyState,
    AttachmentRuntimeSeam,
    AttachmentTransferPermitTimeoutError,
    StoredAttachmentContent,
)
from medre.core.ingress.types import InboundAttachmentContent, IngressProvenance
from msgspec.structs import replace as replace_event

from .config import (
    CAPTION_CHARS_LIMIT,
    REPLY_FALLBACK_TEMPLATE,
    TelegramConfig,
    parse_address,
    parse_message_id,
    parse_reaction_emoji,
)
from .errors import fetch_transient_errors
from .events import edit_event, file_event, message_event, reaction_event
from .profile import CAPABILITIES, VERSION

_REPLY_PAYLOAD_KEYS = frozenset({"text", "reply_native_ref", "reply_fallback_text"})
_ATTACHMENT_PAYLOAD_KEYS = _REPLY_PAYLOAD_KEYS | frozenset({"attachment"})
_REACTION_PAYLOAD_KEYS = frozenset({"reaction_native_ref", "reaction_emoji"})
# One typing chat action holds the composing indicator for about five
# seconds and Telegram exposes no explicit stop, so the action fires only
# while the lease bound covers the indicator's own lifetime.
TYPING_ACTION_SECONDS = 5.0

# One update admission may retry a transiently failed attachment fetch
# through the poll loop's redelivery; past this budget the event admits
# with the honest ``fetch_exhausted`` descriptor instead of wedging the
# poll on a file that never returns. The ledger holds at most
# FETCH_ATTEMPT_TRACK_LIMIT events: a terminal admission retires the
# event's entry, and at the cap the least-recently attempted entry is
# evicted — a full ledger never resets the budgets it still holds.
FETCH_ATTEMPT_BUDGET = 3
FETCH_ATTEMPT_TRACK_LIMIT = 256


class AttachmentFetchRefused(RuntimeError):
    """The Bot API refused a bounded attachment fetch with a stable reason.

    ``reason`` is one of the canonical attachment unavailable codes:
    ``oversized`` (including the Bot API's own 20 MB getFile ceiling),
    ``content_missing`` (the source file is gone or unaddressable), or
    ``malformed_source`` (no downloadable path came back).
    """

    def __init__(self, reason: str) -> None:
        super().__init__(f"Telegram attachment fetch refused: {reason}")
        self.reason = reason


class NativeAttachment(NamedTuple):
    """The one primary media item a Bot API message carries, decoded."""

    file_id: str
    file_unique_id: str
    media_type: str
    kind: str
    filename: str | None
    mime_type: str | None
    size_bytes: int | None
    width: int | None
    height: int | None
    duration_ms: int | None


def topic_id(message) -> int | None:
    """Read one message's forum topic ID; media and text messages share it."""
    return message.message_thread_id if message.is_topic_message else None


def _declared_label(value: object) -> str | None:
    """Keep a sender-controlled label only as a usable non-empty string.

    ``file_name`` and ``mime_type`` ride the sending client's upload
    metadata, and the core descriptor domain rejects anything else: a
    label outside the domain is dropped here so a crafted message cannot
    raise at admission and wedge the poll loop on redelivery.
    """
    return value if isinstance(value, str) and value else None


def _declared_measure(value: object) -> int | None:
    """Keep a sender-controlled measurement only as a nonnegative int."""
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0
        else None
    )


def _duration_ms(duration: object) -> int | None:
    """Scale one Bot API duration into the millisecond descriptor domain."""
    if isinstance(duration, bool) or not isinstance(duration, int) or duration < 0:
        return None
    return duration * 1000


def native_attachment(message) -> NativeAttachment | None:
    """Decode the one primary media item a Bot API message carries.

    A message carries at most one media item, and an animation is
    additionally exposed as a document, so the animation field wins over
    the document twin. Photos arrive as ascending size variants; the
    largest variant names the file_id and the declared dimensions. A
    voice note passes the sending client's declared MIME type through
    and falls back to the OGG/Opus type its Bot API definition implies
    when the optional field is absent; video notes carry no MIME field,
    so their declared MIME types are exact transport facts.
    A video note is round: the Bot API reports a single diameter,
    which is both the declared width and the declared height.

    The declared labels and measurements are sender-controlled, so each
    is kept only within the core descriptor domain and dropped otherwise.
    """
    animation = message.animation
    if animation is not None:
        return NativeAttachment(
            animation.file_id,
            animation.file_unique_id,
            "animation",
            "video",
            _declared_label(animation.file_name),
            _declared_label(animation.mime_type),
            _declared_measure(animation.file_size),
            _declared_measure(animation.width),
            _declared_measure(animation.height),
            _duration_ms(animation.duration),
        )
    photo = message.photo
    if photo:
        size = max(
            photo,
            key=lambda variant: (variant.width or 0) * (variant.height or 0),
        )
        return NativeAttachment(
            size.file_id,
            size.file_unique_id,
            "photo",
            "image",
            None,
            "image/jpeg",
            _declared_measure(size.file_size),
            _declared_measure(size.width),
            _declared_measure(size.height),
            None,
        )
    video = message.video
    if video is not None:
        return NativeAttachment(
            video.file_id,
            video.file_unique_id,
            "video",
            "video",
            _declared_label(video.file_name),
            _declared_label(video.mime_type),
            _declared_measure(video.file_size),
            _declared_measure(video.width),
            _declared_measure(video.height),
            _duration_ms(video.duration),
        )
    audio = message.audio
    if audio is not None:
        return NativeAttachment(
            audio.file_id,
            audio.file_unique_id,
            "audio",
            "audio",
            _declared_label(audio.file_name),
            _declared_label(audio.mime_type),
            _declared_measure(audio.file_size),
            None,
            None,
            _duration_ms(audio.duration),
        )
    voice = message.voice
    if voice is not None:
        return NativeAttachment(
            voice.file_id,
            voice.file_unique_id,
            "voice",
            "audio",
            None,
            _declared_label(getattr(voice, "mime_type", None)) or "audio/ogg",
            _declared_measure(voice.file_size),
            None,
            None,
            _duration_ms(voice.duration),
        )
    note = message.video_note
    if note is not None:
        return NativeAttachment(
            note.file_id,
            note.file_unique_id,
            "video_note",
            "video",
            None,
            None,
            _declared_measure(note.file_size),
            _declared_measure(note.length),
            _declared_measure(note.length),
            _duration_ms(note.duration),
        )
    document = message.document
    if document is not None:
        return NativeAttachment(
            document.file_id,
            document.file_unique_id,
            "document",
            "file",
            _declared_label(document.file_name),
            _declared_label(document.mime_type),
            _declared_measure(document.file_size),
            None,
            None,
            None,
        )
    return None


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


def _reply_pair(
    payload: Mapping[str, object], allowed_keys: frozenset[str]
) -> int | None:
    """Read the all-or-nothing native reply pair from a payload, fail closed."""
    foreign = payload.keys() - allowed_keys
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


def native_reply_id(payload: Mapping[str, object]) -> int | None:
    """Read the native reply target from a rendered payload, fail closed.

    The real adapter and the fake share this gate: only the exact rendered
    payload keys are accepted, the reply pair (``reply_native_ref`` plus
    ``reply_fallback_text``) is all-or-nothing, and the native reference must
    be a canonical positive decimal Telegram message ID. Any foreign key or
    malformed pair is a permanent payload error, never a silent degradation.
    """
    return _reply_pair(payload, _REPLY_PAYLOAD_KEYS)


def delivery_attachment(
    result: RenderingResult,
) -> tuple[AttachmentDescriptor, str, int | None, str | None]:
    """Read the retained attachment one wire call would carry, fail closed.

    The real adapter and the fake share this gate: the payload is exactly
    the caption, the retained attachment descriptor, and the optional
    reply pair; the descriptor must be strictly valid and reference
    retained content, the caption fits the Bot API's 1024-character
    caption bound, and the caption composed with the reply fallback for
    the missing-target re-send fits the same bound. Anything else is a
    permanent payload error, never a silent degradation.
    """
    payload = result.payload
    raw = payload.get("attachment")
    if raw is None:
        raise AdapterPermanentError(
            "Telegram attachment payload requires the attachment descriptor"
        )
    try:
        descriptor = AttachmentDescriptor.from_payload(raw)
    except AttachmentDescriptorError as exc:
        raise AdapterPermanentError(
            f"Telegram attachment payload carries an invalid descriptor: {exc}"
        ) from None
    if not descriptor.retained:
        raise AdapterPermanentError(
            "Telegram attachment delivery requires retained content"
        )
    caption = payload.get("text")
    if not isinstance(caption, str) or len(caption) > CAPTION_CHARS_LIMIT:
        raise AdapterPermanentError(
            f"Telegram caption must be a string of at most {CAPTION_CHARS_LIMIT} characters"
        )
    reply_message_id = _reply_pair(payload, _ATTACHMENT_PAYLOAD_KEYS)
    # _reply_pair validated the reply pair as all-or-nothing strings, so
    # the fallback is a string exactly when a reply target is present.
    fallback_text = cast("str | None", payload.get("reply_fallback_text"))
    # The wire re-send for a missing reply target composes the fallback
    # into the caption, so the combined form must fit the caption bound
    # too — the same fail-closed budget the text delivery path applies.
    if reply_message_id is not None and (
        len(REPLY_FALLBACK_TEMPLATE.format(quote=fallback_text, text=caption))
        > CAPTION_CHARS_LIMIT
    ):
        raise AdapterPermanentError(
            "Telegram reply fallback and caption exceed the "
            f"{CAPTION_CHARS_LIMIT}-character caption bound"
        )
    return descriptor, caption, reply_message_id, fallback_text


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


# Telegram's sendPhoto accepts at most 10 MB photos whose width and
# height sum to at most 10000 pixels at a width/height ratio between
# 1/20 and 20; sendDocument accepts 50 MB and preserves the bytes
# exactly, so retained images outside the photo limits travel as
# documents — as do images whose dimensions the source never declared.
PHOTO_MAX_BYTES = 10 * 1024 * 1024
PHOTO_MAX_DIMENSION_SUM = 10_000
PHOTO_MAX_RATIO = 20


def photo_eligible(descriptor, data: bytes) -> bool:
    """Whether an image fits Telegram's sendPhoto size and dimension limits.

    Both dimensions must be declared and within the geometry bounds;
    absent or degenerate dimensions cannot prove the image fits the
    photo geometry, so it travels as a document, which preserves the
    bytes exactly and has no geometry bounds. The real session and the
    fake share this choice, so the wire method the fake records is the
    wire method the real adapter would call.
    """
    if len(data) > PHOTO_MAX_BYTES:
        return False
    width, height = descriptor.width, descriptor.height
    if not width or not height:
        return False
    if width + height > PHOTO_MAX_DIMENSION_SUM:
        return False
    return max(width, height) / min(width, height) <= PHOTO_MAX_RATIO


def attachment_upload_name(descriptor) -> str:
    """The filename one media upload carries when the source declared none.

    The real session and the fake share this fallback so the upload name
    the fake records can never drift from the wire upload's name.
    """
    return descriptor.filename or (
        "image.jpg" if descriptor.kind == "image" else "attachment"
    )


async def _release_after_read(
    read_task: asyncio.Future[Any],
    permit_cm: contextlib.AbstractAsyncContextManager[None],
) -> None:
    """Release one transfer permit only after its stalled read stops.

    The deadline or a cancellation cuts the waiter, not the worker: this
    reaper keeps the permit held until the actual read finishes, so the
    concurrency limit still counts the read that is still running and no
    replacement read can start in its place.
    """
    try:
        await read_task
    except Exception:  # nosec B110 - the stalled result is discarded
        pass
    finally:
        await permit_cm.__aexit__(None, None, None)


def delivery_attachment_seam(ctx: AdapterContext | None) -> AttachmentRuntimeSeam:
    """Resolve the runtime seam one attachment delivery requires, fail closed.

    The real adapter and the fake share this gate: a stopped context, a
    missing policy snapshot, or a disabled one refuses the delivery
    permanently before any permit, load, or wire call. A permissive
    content loader never substitutes for the policy snapshot — storage
    re-verifies the association and integrity on every load but carries
    no enabled flag and no budget of its own.
    """
    seam = ctx.attachments if ctx is not None else None
    if seam is None:
        raise AdapterPermanentError(
            "Telegram attachment delivery requires the runtime attachment policy"
        )
    if not seam.policy.enabled:
        raise AdapterPermanentError(
            "Telegram attachment delivery requires an enabled attachment policy"
        )
    return seam


def refuse_stored_content_over_budget(
    policy: AttachmentPolicyState, stored: StoredAttachmentContent
) -> None:
    """Refuse stored content the current attachment budget no longer fits.

    Content retained under a larger budget must not reach the wire after
    the budget shrinks, so the delivery path re-measures every verified
    load against the current policy snapshot — the real adapter before
    its wire call starts, the fake before its record commits. The
    refusal is permanent: replaying the same load against the same
    policy cannot fit.
    """
    if stored.size_bytes > policy.max_attachment_bytes:
        raise AdapterPermanentError(
            "Telegram attachment content exceeds the configured attachment budget"
        )


if TYPE_CHECKING:
    from aiogram.types import Message, MessageReactionUpdated, Update, User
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
        self._fetch_attempts: dict[str, int] = {}
        # Reapers that keep a transfer permit held while a stalled blob
        # read drains past its deadline. Strong references only: asyncio
        # keeps weak ones and would drop a running task.
        self._stalled_transfers: set[asyncio.Task[None]] = set()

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
        provenance: IngressProvenance = (
            "recovered" if self._is_stale_event(event) else "live"
        )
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
            provenance: IngressProvenance = (
                "recovered" if self._is_stale_event(event) else "live"
            )
            try:
                await self.admit_inbound(event, provenance)
            except DuplicateEventError:
                pass

    def _reply_target(self, message: Message, chat: str) -> NativeRef | None:
        external = message.external_reply
        if message.reply_to_message is not None:
            # Message IDs are chat-scoped and forum topics share that ID
            # space, so chat plus message ID names the target: same-topic
            # replies and the implicit topic-root link carry no thread.
            return NativeRef(
                self.adapter_id,
                chat,
                str(message.reply_to_message.message_id),
            )
        if (
            external is not None
            and external.chat is not None
            and external.message_id is not None
            and external.message_id > 0
        ):
            # A reply to a message in another forum topic arrives as
            # external_reply, which names its target through its own chat
            # and message ID and carries no topic identity.
            return NativeRef(
                self.adapter_id,
                str(external.chat.id),
                str(external.message_id),
            )
        return None

    async def _admit_message(self, message: Message) -> None:
        topic = topic_id(message)
        chat = str(message.chat.id)
        thread = str(topic) if topic is not None else None
        address = chat if thread is None else f"{chat}/{thread}"
        sender = message.from_user
        if address not in self._config.chat_allowlist or sender is None:
            return
        reply = self._reply_target(message, chat)
        attachment = native_attachment(message)
        if attachment is not None:
            await self._admit_file_message(
                message, chat, thread, sender, attachment, reply
            )
            return
        if not message.text:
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
            reply=reply,
        )
        provenance: IngressProvenance = (
            "recovered" if self._is_stale_event(event) else "live"
        )
        try:
            await self.admit_inbound(event, provenance)
        except DuplicateEventError:
            pass

    async def _admit_file_message(
        self,
        message: Message,
        chat: str,
        thread: str | None,
        sender: User,
        attachment: NativeAttachment,
        reply: NativeRef | None,
    ) -> None:
        """Decode one media message into a ``message.file`` event.

        Bytes are fetched only while the runtime attachment policy is
        enabled, within one transfer permit, and under the policy
        snapshot: a known-oversize declaration refuses before any
        download and the bounded stream refuses mid-download, including
        through the Bot API's own 20 MB getFile ceiling. Backlog media
        keeps its bytes unacquired, and every refusal admits the honest
        unavailable descriptor — content is never fabricated.
        """
        declared = AttachmentDescriptor(
            kind=attachment.kind,
            filename=attachment.filename,
            mime_type=attachment.mime_type,
            size_bytes=attachment.size_bytes,
            width=attachment.width,
            height=attachment.height,
            duration_ms=attachment.duration_ms,
        )
        event = file_event(
            self.adapter_id,
            chat_id=chat,
            thread_id=thread,
            message_id=str(message.message_id),
            caption=message.caption or "",
            timestamp=message.date,
            author_id=str(sender.id),
            author_name=sender.full_name,
            descriptor_payload=declared.to_declared_payload(),
            media_type=attachment.media_type,
            file_unique_id=attachment.file_unique_id,
            media_group_id=message.media_group_id,
            reply=reply,
        )
        provenance: IngressProvenance = (
            "recovered" if self._is_stale_event(event) else "live"
        )
        if provenance == "recovered":
            await self._admit_without_bytes(
                event, declared, "history_suppressed", provenance
            )
            return
        seam = self.ctx.attachments if self.ctx is not None else None
        if seam is None or not seam.policy.enabled:
            await self._admit_without_bytes(
                event, declared, "policy_disabled", provenance
            )
            return
        if (
            declared.size_bytes is not None
            and declared.size_bytes > seam.policy.max_attachment_bytes
        ):
            await self._admit_without_bytes(event, declared, "oversized", provenance)
            return
        session = self._session
        if session is None:
            # stop() may have nulled the session while this admission was
            # in flight; the poll loop treats the raise as an interrupted
            # callback and retries, never dereferencing a closed session.
            raise RuntimeError("Telegram session is unavailable")
        try:
            async with seam.permits.acquire():
                async with asyncio.timeout(seam.policy.transfer_timeout_seconds):
                    data = await session.fetch_attachment(
                        attachment.file_id,
                        max_bytes=seam.policy.max_attachment_bytes,
                        timeout_seconds=seam.policy.transfer_timeout_seconds,
                    )
        except AttachmentFetchRefused as exc:
            await self._admit_without_bytes(event, declared, exc.reason, provenance)
            return
        except fetch_transient_errors():
            # A recoverable transport failure leaves the update pending:
            # the poll loop never advanced its offset, so it re-fetches
            # and re-admits. Anything outside the transport family is a
            # code or contract bug and propagates; the bounded budget
            # covers only the recoverable family.
            attempts = self._fetch_attempts.get(event.event_id, 0) + 1
            if attempts < FETCH_ATTEMPT_BUDGET:
                # Re-inserting keeps the dict's insertion order as
                # recency, so the cap evicts the least-recently attempted
                # event one entry at a time instead of resetting the
                # budget of every event the ledger still holds.
                self._fetch_attempts.pop(event.event_id, None)
                while len(self._fetch_attempts) >= FETCH_ATTEMPT_TRACK_LIMIT:
                    self._fetch_attempts.pop(next(iter(self._fetch_attempts)))
                self._fetch_attempts[event.event_id] = attempts
                raise
            await self._admit_without_bytes(
                event, declared, "fetch_exhausted", provenance
            )
            return
        # The decode verifies its bytes by downloading them bounded and
        # hashing them; core computes the authoritative content identity
        # from the same bytes it admits atomically. The file event builder
        # always carries the telegram block this decode extends — a missing
        # block is a builder contract bug, never an empty extension base.
        assert event.metadata.native is not None
        telegram_native = event.metadata.native.data["telegram"]
        assert isinstance(telegram_native, dict)
        native = dict(telegram_native)
        native["sha256"] = sha256(data).hexdigest()
        event = replace_event(
            event,
            metadata=EventMetadata(native=NativeMetadata(data={"telegram": native})),
        )
        try:
            await self.admit_inbound(
                event,
                provenance,
                attachment=InboundAttachmentContent(
                    data=data, declared_size=declared.size_bytes
                ),
            )
        except DuplicateEventError:
            pass
        # A terminal admission retires the event's ledger entry, so a
        # later redelivery of the same event starts with a fresh budget.
        self._fetch_attempts.pop(event.event_id, None)

    async def _admit_without_bytes(
        self,
        event,
        declared: AttachmentDescriptor,
        reason: str,
        provenance: IngressProvenance,
    ) -> None:
        """Admit the event with the honest unavailable descriptor."""
        payload = dict(event.payload)
        payload["attachment"] = declared.with_unavailable(reason).to_payload()
        try:
            await self.admit_inbound(replace_event(event, payload=payload), provenance)
        except DuplicateEventError:
            pass
        self._fetch_attempts.pop(event.event_id, None)

    def _reap_after_read(self, read_task: asyncio.Future[Any], permit_cm: Any) -> None:
        """Hand one held permit to a reaper until the actual read stops."""
        reaper = asyncio.ensure_future(_release_after_read(read_task, permit_cm))
        reaper.add_done_callback(self._stalled_transfers.discard)
        self._stalled_transfers.add(reaper)

    async def _deliver_attachment(
        self,
        result: RenderingResult,
        chat: int,
        topic: int | None,
    ) -> AdapterHandoffResult:
        """Deliver one retained attachment through the runtime seam.

        The bytes load from storage under one transfer permit and one
        policy deadline that also covers the wire call, so a slow upload
        counts against the same budget as its fetch. The shared seam gate
        refuses a missing or disabled policy before any transfer, and the
        load re-measures its verified bytes against the current policy
        snapshot, so content retained under a larger budget never reaches
        the wire. Images within the photo limits travel as photos, the
        rest as documents; content that fails to load is a permanent
        refusal — storage re-verifies the association and integrity on
        every load, and the refusal path never substitutes bytes.
        """
        descriptor, caption, reply_message_id, reply_fallback_text = (
            delivery_attachment(result)
        )
        # Bound once before the awaits: stop() can null the session while
        # the permit or the load is in flight, and a dereference after
        # that would raise an unclassified AttributeError.
        session = self._session
        if session is None or not self._accepting:
            raise AdapterSendError("Telegram session is unavailable")
        ctx = self.ctx
        seam = delivery_attachment_seam(ctx)
        provenance = result.attempt_provenance
        sink = ctx.report_delivery_feedback if ctx is not None else None
        upload_started = False
        permit_cm = seam.permits.acquire()
        held = False
        try:
            await permit_cm.__aenter__()
            held = True
            load_task = asyncio.ensure_future(
                seam.content.load_for_event(
                    result.event_id,
                    # delivery_attachment proved the descriptor retained,
                    # and retained content always carries its ref.
                    cast("str", descriptor.content_ref),
                )
            )
            async with asyncio.timeout(seam.policy.transfer_timeout_seconds):
                try:
                    stored = await asyncio.shield(load_task)
                except asyncio.CancelledError:
                    # The deadline or a shutdown cancellation cut the
                    # waiter, not the load: the worker keeps draining past
                    # this wait, so the permit must keep counting the
                    # stalled transfer — hand it to a reaper that releases
                    # only once the actual load stops.
                    held = False
                    self._reap_after_read(load_task, permit_cm)
                    raise
                refuse_stored_content_over_budget(seam.policy, stored)
                upload_started = True
                sent = await session.send_attachment(
                    chat,
                    topic,
                    descriptor,
                    stored.data,
                    caption,
                    reply_message_id,
                    reply_fallback_text,
                    timeout_seconds=seam.policy.transfer_timeout_seconds,
                )
        except AttachmentContentUnavailableError as exc:
            raise AdapterPermanentError(
                f"Telegram attachment content is unavailable ({exc.reason})"
            ) from None
        except AttachmentTransferPermitTimeoutError as exc:
            raise AdapterSendError(
                "Telegram attachment transfer permit was unavailable"
            ) from exc
        except asyncio.CancelledError:
            # The wire call may have accepted the request before
            # cancellation; core accepts exact-attempt terminal feedback
            # while in_progress. A cancellation before the upload started
            # sent nothing, so the attempt stays replayable and the
            # cancellation propagates without terminal feedback.
            if not upload_started:
                raise
            if provenance is not None and sink is not None:
                try:
                    async with asyncio.timeout(1.0):
                        acknowledged = await sink(
                            DeferredHandoffFailed(
                                attempt_provenance=provenance,
                                outcome="permanent_failed",
                                error="Telegram attachment acceptance is unknown after cancellation; inspect before replay",
                            )
                        )
                    if acknowledged != "committed" and ctx is not None:
                        ctx.logger.warning(
                            "Telegram cancelled-attachment checkpoint was not confirmed"
                        )
                except Exception:
                    if ctx is not None:
                        ctx.logger.warning(
                            "Telegram cancelled-attachment checkpoint failed"
                        )
            raise
        except TimeoutError:
            # The policy deadline can cut the load or the upload. Only an
            # upload that already started carries acceptance uncertainty:
            # core must not replay an attempt Telegram may have accepted.
            if not upload_started:
                raise AdapterSendError(
                    "Telegram attachment transfer exceeded its deadline"
                ) from None
            raise AdapterPermanentError(
                "Telegram attachment acceptance is unknown after the transfer "
                "deadline; inspect the chat before replay"
            ) from None
        finally:
            if held:
                await permit_cm.__aexit__(None, None, None)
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
        chat, topic = delivery_destination(result, self._config.chat_allowlist)
        if "attachment" in result.payload:
            return await self._deliver_attachment(result, chat, topic)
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
            # The reaction branch returned above, so delivery_text proved
            # the body a string.
            sent = await self._session.send(
                chat, topic, cast("str", text), reply_message_id, reply_fallback_text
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
