"""Network-free Telegram adapter used by configuration smoke tests."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from itertools import count
from typing import cast

from medre.core.contracts import (
    AdapterContext,
    AdapterContract,
    AdapterHandoffResult,
    AdapterInfo,
    AdapterPermanentError,
    AdapterRole,
    AdapterSendError,
)
from medre.core.contracts.typing import TypingUpdate
from medre.core.events.canonical import CanonicalEvent, NativeRef
from medre.core.events.kinds import EventKind
from medre.core.ingress.content import (
    AttachmentContentUnavailableError,
    AttachmentTransferPermitTimeoutError,
)
from medre.core.rendering.renderer import RenderingResult

from .adapter import (
    TYPING_ACTION_SECONDS,
    attachment_upload_name,
    delivery_attachment,
    delivery_attachment_seam,
    delivery_destination,
    delivery_reply_fallback,
    delivery_text,
    native_reaction,
    native_reply_id,
    photo_eligible,
    refuse_stored_content_over_budget,
)
from .config import SAMPLE_CHANNEL, parse_address
from .events import edit_event, fake_event, file_event, reaction_event
from .profile import CAPABILITIES, VERSION

# One allocator per adapter ID, held at module level so a new fake
# instance continues that adapter's namespace instead of restarting at 1
# and re-minting IDs of events another instance already carried. Ingress
# (make_event) and delivery (deliver) share it, keeping IDs unique
# positive decimals usable as reply targets.
_NATIVE_IDS: dict[str, count[int]] = {}


def _next_native_id(adapter_id: str) -> str:
    allocator = _NATIVE_IDS.get(adapter_id)
    if allocator is None:
        allocator = count(1)
        _NATIVE_IDS[adapter_id] = allocator
    return str(next(allocator))


class FakeTelegramAdapter(AdapterContract):
    platform = "telegram"
    role = AdapterRole.PRESENTATION

    def __init__(
        self, adapter_id: str, chat_allowlist: tuple[str, ...] = (SAMPLE_CHANNEL,)
    ) -> None:
        super().__init__()
        # The real adapter validates every allowlist address through the
        # same parser at configuration time, so the fake refuses an
        # unparseable scope at construction instead of failing a delivery
        # with a raw parser error later.
        for address in chat_allowlist:
            parse_address(address)
        self.adapter_id = adapter_id
        self._capabilities = CAPABILITIES
        self.chat_allowlist = chat_allowlist
        self.ctx: AdapterContext | None = None
        # One entry per delivered typing indicator: (chat, topic or None).
        self.sent_typing: list[tuple[int, int | None]] = []
        # One entry per delivered reaction, exactly the set_reaction wire
        # arguments: (chat, message id, emoji).
        self.sent_reactions: list[tuple[int, int, str]] = []
        # One entry per delivered attachment: (chat, topic or None, kind,
        # filename, byte length, wire method) — the same budget gates, the
        # same upload name, and the same photo/document choice as the real
        # adapter, without the wire upload.
        self.sent_attachments: list[tuple[int, int | None, str, str, int, str]] = []

    async def send_typing(self, update: TypingUpdate) -> None:
        """Record the native chat action the real adapter would send."""
        if self.ctx is None:
            raise AdapterSendError("the Telegram fake is stopped")
        if update.target.adapter_id != self.adapter_id:
            raise AdapterSendError(
                "the Telegram fake is unavailable for foreign typing targets"
            )
        if update.target.channel_id not in self.chat_allowlist:
            raise AdapterPermanentError(
                "Telegram typing destination must be an allowed chat or topic"
            )
        if not update.typing:
            # Telegram exposes no stop for the indicator, so a clear update
            # records nothing and a lease shorter than the indicator's own
            # lifetime fires no action either.
            return
        if update.timeout_seconds < TYPING_ACTION_SECONDS:
            return
        chat, topic = parse_address(update.target.channel_id)
        self.sent_typing.append((chat, topic))

    async def start(self, ctx: AdapterContext) -> None:
        self.ctx = ctx
        self._mark_started(ctx)

    async def stop(self, timeout: float = 5.0) -> None:
        self.ctx = None

    async def health_check(self) -> AdapterInfo:
        return AdapterInfo(
            self.adapter_id,
            self.platform,
            self.role,
            VERSION,
            CAPABILITIES,
            "healthy" if self.ctx else "unknown",
        )

    def make_event(
        self, *, text: str, event_kind: str, reply_to_native_id: str | None = None
    ) -> CanonicalEvent:
        if event_kind != EventKind.MESSAGE_TEXT:
            raise ValueError("the Telegram fake supports text messages")
        timestamp = self.ctx.clock() if self.ctx else datetime.now(UTC)
        reply = (
            NativeRef(self.adapter_id, SAMPLE_CHANNEL, reply_to_native_id)
            if reply_to_native_id is not None
            else None
        )
        return fake_event(
            self.adapter_id,
            text,
            timestamp,
            reply=reply,
            message_id=_next_native_id(self.adapter_id),
        )

    def make_file_event(
        self,
        *,
        filename: str | None = None,
        kind: str = "file",
        mime_type: str | None = None,
        size_bytes: int | None = None,
        caption: str = "",
        unavailable_reason: str | None = None,
    ) -> CanonicalEvent:
        """Build one attachment event consistent with the shared declaration.

        Without *unavailable_reason* the descriptor is the wire-declared
        (retention-pending) form an admitting decode supplies; with one it
        is the honest unavailable form a descriptor-only write requires.
        """
        from medre.core.events.attachments import AttachmentDescriptor

        descriptor = AttachmentDescriptor(
            kind=kind,
            filename=filename,
            mime_type=mime_type,
            size_bytes=size_bytes,
        )
        descriptor_payload = (
            descriptor.with_unavailable(unavailable_reason).to_payload()
            if unavailable_reason is not None
            else descriptor.to_declared_payload()
        )
        timestamp = self.ctx.clock() if self.ctx else datetime.now(UTC)
        return file_event(
            self.adapter_id,
            chat_id=SAMPLE_CHANNEL,
            thread_id=None,
            message_id=_next_native_id(self.adapter_id),
            caption=caption,
            timestamp=timestamp,
            author_id="2",
            author_name="Example sender",
            descriptor_payload=descriptor_payload,
            media_type=kind,
            file_unique_id=f"fake-{descriptor_payload['kind']}",
        )

    def make_edit_event(self, *, target_native_id: str, text: str) -> CanonicalEvent:
        """Build one edit event consistent with the shared declaration."""
        timestamp = self.ctx.clock() if self.ctx else datetime.now(UTC)
        return edit_event(
            self.adapter_id,
            chat_id=SAMPLE_CHANNEL,
            thread_id=None,
            message_id=target_native_id,
            text=text,
            edited_at=timestamp,
            author_id="2",
            author_name="Example sender",
        )

    def make_reaction_event(
        self, *, target_native_id: str, emoji: str, actor_id: str = "2"
    ) -> CanonicalEvent:
        """Build one reaction event consistent with the shared declaration."""
        timestamp = self.ctx.clock() if self.ctx else datetime.now(UTC)
        return reaction_event(
            self.adapter_id,
            chat_id=SAMPLE_CHANNEL,
            message_id=target_native_id,
            emoji=emoji,
            timestamp=timestamp,
            actor_id=actor_id,
            actor_name="Example sender",
        )

    async def deliver(self, result: RenderingResult) -> AdapterHandoffResult:
        if not self.ctx:
            raise AdapterSendError("the Telegram fake is stopped")
        # Share the real adapter's destination, payload, body, and reply
        # budget gates so the offline lane refuses the same misrouted or
        # malformed sends.
        chat, topic = delivery_destination(result, self.chat_allowlist)
        if "attachment" in result.payload:
            descriptor, _caption, _reply_id, _fallback = delivery_attachment(result)
            # The same fail-closed seam gate the real adapter runs: a
            # stopped, missing, or disabled policy refuses before any
            # permit or load, however permissive the content loader is.
            seam = delivery_attachment_seam(self.ctx)
            try:
                async with seam.permits.acquire():
                    async with asyncio.timeout(seam.policy.transfer_timeout_seconds):
                        stored = await seam.content.load_for_event(
                            result.event_id,
                            # delivery_attachment proved the descriptor
                            # retained, and retained content always carries
                            # its ref.
                            cast("str", descriptor.content_ref),
                        )
            except AttachmentContentUnavailableError as exc:
                raise AdapterPermanentError(
                    f"Telegram attachment content is unavailable ({exc.reason})"
                ) from None
            except AttachmentTransferPermitTimeoutError as exc:
                raise AdapterSendError(
                    "Telegram attachment transfer permit was unavailable"
                ) from exc
            except TimeoutError:
                raise AdapterSendError(
                    "Telegram attachment transfer exceeded its deadline"
                ) from None
            # The same budget re-measure the real adapter runs before its
            # wire call, so stored content over the current budget records
            # nothing.
            refuse_stored_content_over_budget(seam.policy, stored)
            # The load succeeded, so the fake commits the one record of the
            # transaction here, exactly where the real adapter would have
            # accepted the wire upload: every failure path above raises
            # before anything is recorded.
            wire_method = (
                "photo"
                if descriptor.kind == "image"
                and photo_eligible(descriptor, stored.data)
                else "document"
            )
            self.sent_attachments.append(
                (
                    chat,
                    topic,
                    descriptor.kind,
                    attachment_upload_name(descriptor),
                    len(stored.data),
                    wire_method,
                )
            )
            return AdapterHandoffResult(
                native_message_id=_next_native_id(self.adapter_id),
                native_channel_id=str(chat),
                native_thread_id=str(topic) if topic is not None else None,
                confirmation_level="remote_service",
            )
        reaction = native_reaction(result.payload)
        if reaction is None:
            delivery_reply_fallback(
                result, native_reply_id(result.payload), delivery_text(result)
            )
            return AdapterHandoffResult(
                native_message_id=_next_native_id(self.adapter_id),
                native_channel_id=str(chat),
                native_thread_id=str(topic) if topic is not None else None,
                confirmation_level="remote_service",
            )
        reaction_message_id, emoji = reaction
        self.sent_reactions.append((chat, reaction_message_id, emoji))
        return AdapterHandoffResult(
            native_channel_id=str(chat),
            native_thread_id=None,
            confirmation_level="remote_service",
            metadata={"telegram": {"reaction_applied": True}},
        )
