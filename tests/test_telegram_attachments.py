"""Telegram attachment leg: capability, decode, budgets, and delivery.

The Bot API surface pins this leg: bot-received files download through
``getFile`` with its 20 MB server ceiling, and outbound media travels
through ``sendDocument``/``sendPhoto``. Bytes are verified by downloading
them bounded and hashing them; core computes the authoritative content
identity from the same bytes.
"""

import asyncio
import logging
import threading
import time
from datetime import UTC, datetime, timedelta
from hashlib import sha256 as sha256_hex
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from medre.core.contracts import (
    AdapterContext,
    AdapterPermanentError,
    AdapterSendError,
    DuplicateEventError,
)
from medre.core.events import EventKind
from medre.core.events.attachments import AttachmentDescriptor
from medre.core.ingress import (
    AttachmentPolicyState,
    AttachmentRuntimeSeam,
    AttachmentTransferPermits,
    AttachmentTransferPermitTimeoutError,
    InboundAttachmentContent,
)
from medre.core.ingress.content import (
    AttachmentContentUnavailableError,
    StoredAttachmentContent,
)
from medre.core.rendering.renderer import RenderingResult

from medre.adapters.telegram.adapter import (
    FETCH_ATTEMPT_TRACK_LIMIT,
    PHOTO_MAX_BYTES,
    AttachmentFetchRefused,
    TelegramAdapter,
    delivery_attachment,
    native_attachment,
)
from medre.adapters.telegram.config import (
    CAPTION_CHARS_LIMIT,
    SAMPLE_CHANNEL,
    TelegramConfig,
)
from medre.adapters.telegram.fake import FakeTelegramAdapter
from medre.adapters.telegram.profile import CAPABILITIES

PLAIN = SAMPLE_CHANNEL
START = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
TEN_MIB = 10_485_760


def test_capabilities_declare_native_attachment_carry():
    """Telegram bots fetch bot-received files and carry retained bytes."""
    assert CAPABILITIES.attachments is True


# ---------------------------------------------------------------------------
# Duck-typed Bot API message stand-ins (attribute names match aiogram types;
# the SDK suite pins the wire shapes against the real models).
# ---------------------------------------------------------------------------


def sender(sender_id=13):
    return SimpleNamespace(id=sender_id, is_bot=False, full_name="Example sender")


def media_size(width=90, height=90, file_id="photo-small", file_size=None):
    return SimpleNamespace(
        file_id=file_id,
        file_unique_id=f"unique-{file_id}",
        width=width,
        height=height,
        file_size=file_size,
    )


def media_message(
    message_id=61,
    *,
    chat_id=PLAIN,
    date=START,
    text=None,
    caption=None,
    media_group_id=None,
    **media,
):
    fields = {
        name: None
        for name in (
            "document",
            "photo",
            "video",
            "animation",
            "audio",
            "voice",
            "video_note",
            "reply_to_message",
            "external_reply",
            "edit_date",
        )
    }
    fields.update(media)
    return SimpleNamespace(
        message_id=message_id,
        chat=SimpleNamespace(id=chat_id),
        date=date,
        from_user=sender(),
        text=text,
        caption=caption,
        media_group_id=media_group_id,
        is_topic_message=False,
        message_thread_id=None,
        **fields,
    )


def document(file_id="doc-file-id", filename="notes.txt", mime="text/plain", size=5):
    return SimpleNamespace(
        file_id=file_id,
        file_unique_id=f"unique-{file_id}",
        file_name=filename,
        mime_type=mime,
        file_size=size,
    )


def attachment_seam(*, enabled=True, max_attachment_bytes=TEN_MIB, content=None):
    return AttachmentRuntimeSeam(
        policy=AttachmentPolicyState(
            enabled=enabled,
            max_attachment_bytes=max_attachment_bytes,
            transfer_timeout_seconds=60.0,
        ),
        permits=AttachmentTransferPermits(
            max_concurrent=1, acquire_timeout_seconds=1.0
        ),
        content=content if content is not None else AsyncMock(),
    )


def build_adapter(*, attachments=None, session=None, admit=None, clock=None):
    adapter = TelegramAdapter(TelegramConfig("tg", (PLAIN,)))
    admit = admit if admit is not None else AsyncMock()
    adapter.ctx = AdapterContext(
        adapter_id=adapter.adapter_id,
        publish_inbound=AsyncMock(),
        logger=logging.getLogger(__name__),
        clock=clock if clock is not None else (lambda: START),
        shutdown_event=asyncio.Event(),
        admit_inbound=admit,
        attachments=attachments,
    )
    adapter._mark_started(adapter.ctx)
    adapter._accepting = True
    adapter._session = session
    return adapter, admit


def admit_calls(admit):
    return [(call.args, call.kwargs) for call in admit.await_args_list]


# ---------------------------------------------------------------------------
# Native media decode
# ---------------------------------------------------------------------------


def test_native_attachment_maps_document_to_the_file_kind():
    media = document(size=320)
    decoded = native_attachment(media_message(document=media))
    assert decoded.file_id == "doc-file-id"
    assert decoded.file_unique_id == "unique-doc-file-id"
    assert decoded.media_type == "document"
    assert decoded.kind == "file"
    assert decoded.filename == "notes.txt"
    assert decoded.mime_type == "text/plain"
    assert decoded.size_bytes == 320


def test_native_attachment_prefers_the_animation_over_its_document_twin():
    twin = document(file_id="doc-twin", mime="video/mp4")
    animation = SimpleNamespace(
        file_id="anim-file-id",
        file_unique_id="unique-anim",
        file_name="clip.gif",
        mime_type="video/mp4",
        file_size=4321,
        width=320,
        height=240,
        duration=3,
    )
    decoded = native_attachment(media_message(document=twin, animation=animation))
    assert decoded.file_id == "anim-file-id"
    assert decoded.media_type == "animation"
    assert decoded.kind == "video"
    assert decoded.duration_ms == 3000


def test_native_attachment_selects_the_largest_photo_size():
    sizes = [
        media_size(90, 90, "photo-small", file_size=900),
        media_size(1280, 720, "photo-large", file_size=12345),
    ]
    decoded = native_attachment(media_message(photo=sizes))
    assert decoded.file_id == "photo-large"
    assert decoded.media_type == "photo"
    assert decoded.kind == "image"
    assert decoded.filename is None
    assert decoded.mime_type == "image/jpeg"
    assert decoded.size_bytes == 12345
    assert (decoded.width, decoded.height) == (1280, 720)


def test_native_attachment_maps_voice_and_video_note_media():
    voice = SimpleNamespace(
        file_id="voice-file-id",
        file_unique_id="unique-voice",
        mime_type="audio/ogg",
        file_size=7000,
        duration=2,
    )
    decoded = native_attachment(media_message(voice=voice))
    assert decoded.media_type == "voice"
    assert decoded.kind == "audio"
    assert decoded.mime_type == "audio/ogg"
    assert decoded.filename is None
    assert decoded.duration_ms == 2000

    # The voice default only applies when the sending client declared no
    # mime type: a declared label passes through untouched.
    mpeg = SimpleNamespace(
        file_id="mpeg-voice-file-id",
        file_unique_id="unique-mpeg-voice",
        mime_type="audio/mpeg",
        file_size=8000,
        duration=3,
    )
    decoded = native_attachment(media_message(voice=mpeg))
    assert decoded.media_type == "voice"
    assert decoded.mime_type == "audio/mpeg"

    note = video_note()
    decoded = native_attachment(media_message(video_note=note))
    assert decoded.media_type == "video_note"
    assert decoded.kind == "video"
    assert decoded.mime_type is None
    assert decoded.duration_ms == 4000
    # A video note is round: the Bot API reports one diameter, which is
    # both the declared width and the declared height.
    assert (decoded.width, decoded.height) == (240, 240)


def test_native_attachment_defaults_voice_mime_to_ogg_when_absent():
    """A voice namespace without a declared mime type still decodes as OGG."""
    voice = SimpleNamespace(
        file_id="bare-voice-file-id",
        file_unique_id="unique-bare-voice",
        file_size=9000,
        duration=4,
    )
    decoded = native_attachment(media_message(voice=voice))
    assert decoded.media_type == "voice"
    assert decoded.kind == "audio"
    assert decoded.mime_type == "audio/ogg"
    assert decoded.filename is None
    assert decoded.duration_ms == 4000


def test_native_attachment_drops_domain_invalid_client_metadata():
    """Sender-controlled declared fields ride the client's upload metadata.

    The core descriptor domain rejects empty strings and negative or
    non-integer measurements, and admission serializes the declared
    payload through that domain; a message whose declared fields fall
    outside it must decode with those fields dropped instead of raising
    and wedging the poll loop on redelivery.
    """
    media = document(filename="", mime="", size=-5)
    decoded = native_attachment(media_message(document=media))
    assert decoded.filename is None
    assert decoded.mime_type is None
    assert decoded.size_bytes is None

    animation = SimpleNamespace(
        file_id="anim-file-id",
        file_unique_id="unique-anim",
        file_name="clip.gif",
        mime_type="video/mp4",
        file_size=4321,
        width=320,
        height=240,
        duration=-1,
    )
    decoded = native_attachment(media_message(animation=animation))
    assert (decoded.width, decoded.height) == (320, 240)
    assert decoded.duration_ms is None


def video_note(**overrides):
    """Build one video-note stand-in; names match aiogram's ``VideoNote``."""
    fields = {
        "file_id": "note-file-id",
        "file_unique_id": "unique-note",
        "length": 240,
        "duration": 4,
        "thumbnail": None,
        "file_size": 8000,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


@pytest.mark.sdk
def test_video_note_stub_carries_the_real_aiogram_field_set():
    """The stub mirrors the installed model, so a renamed field breaks the pin."""
    from aiogram.types import VideoNote

    assert set(video_note().__dict__) == set(VideoNote.model_fields)


def test_text_only_message_decodes_no_attachment():
    assert native_attachment(media_message(text="hi")) is None


# ---------------------------------------------------------------------------
# Ingress with budgets
# ---------------------------------------------------------------------------


async def test_document_message_admits_verified_bytes():
    session = SimpleNamespace(fetch_attachment=AsyncMock(return_value=b"hello"))
    adapter, admit = build_adapter(
        attachments=attachment_seam(),
        session=session,
    )
    await adapter._on_update(
        SimpleNamespace(
            edited_message=None,
            message_reaction=None,
            message=media_message(document=document()),
        )
    )
    session.fetch_attachment.assert_awaited_once_with(
        "doc-file-id", max_bytes=TEN_MIB, timeout_seconds=60.0
    )
    (event, provenance), kwargs = admit_calls(admit)[0]
    assert provenance == "live"
    assert kwargs == {
        "attachment": InboundAttachmentContent(data=b"hello", declared_size=5)
    }
    assert event.event_kind == EventKind.MESSAGE_FILE
    assert event.source_channel_id == PLAIN
    assert event.source_native_ref.native_message_id == "61"
    assert event.payload["text"] == ""
    assert event.payload["attachment"] == {
        "kind": "file",
        "filename": "notes.txt",
        "mime_type": "text/plain",
        "size_bytes": 5,
    }
    native = event.metadata.native.data["telegram"]
    assert native["media_type"] == "document"
    assert native["file_unique_id"] == "unique-doc-file-id"
    assert native["sha256"] == sha256_hex(b"hello").hexdigest()


async def test_policy_disabled_admits_the_descriptor_without_fetching():
    session = SimpleNamespace(fetch_attachment=AsyncMock(return_value=b"hello"))
    for attachments in (attachment_seam(enabled=False), None):
        adapter, admit = build_adapter(attachments=attachments, session=session)
        await adapter._on_update(
            SimpleNamespace(
                edited_message=None,
                message_reaction=None,
                message=media_message(document=document()),
            )
        )
        session.fetch_attachment.assert_not_awaited()
        (event, provenance), kwargs = admit_calls(admit)[-1]
        assert provenance == "live"
        assert kwargs == {"attachment": None}
        assert event.payload["attachment"] == {
            "kind": "file",
            "filename": "notes.txt",
            "mime_type": "text/plain",
            "size_bytes": 5,
            "unavailable_reason": "policy_disabled",
        }


async def test_declared_oversize_refuses_before_any_download():
    session = SimpleNamespace(fetch_attachment=AsyncMock(return_value=b"hello"))
    adapter, admit = build_adapter(
        attachments=attachment_seam(max_attachment_bytes=4),
        session=session,
    )
    await adapter._on_update(
        SimpleNamespace(
            edited_message=None,
            message_reaction=None,
            message=media_message(document=document(size=5)),
        )
    )
    session.fetch_attachment.assert_not_awaited()
    (event, _), kwargs = admit_calls(admit)[-1]
    assert kwargs == {"attachment": None}
    assert event.payload["attachment"]["unavailable_reason"] == "oversized"


async def test_stream_oversize_refusal_admits_the_oversized_descriptor():
    session = SimpleNamespace(
        fetch_attachment=AsyncMock(side_effect=AttachmentFetchRefused("oversized"))
    )
    adapter, admit = build_adapter(
        attachments=attachment_seam(),
        session=session,
    )
    await adapter._on_update(
        SimpleNamespace(
            edited_message=None,
            message_reaction=None,
            # No wire-declared size: the bound fires mid-stream.
            message=media_message(document=document(size=None)),
        )
    )
    session.fetch_attachment.assert_awaited_once()
    (event, _), kwargs = admit_calls(admit)[-1]
    assert kwargs == {"attachment": None}
    assert event.payload["attachment"]["unavailable_reason"] == "oversized"


async def test_backlog_media_is_admitted_unfetched_as_history_suppressed():
    session = SimpleNamespace(fetch_attachment=AsyncMock(return_value=b"hello"))
    adapter, admit = build_adapter(
        attachments=attachment_seam(),
        session=session,
    )
    stale = media_message(date=START - timedelta(seconds=5), document=document())
    await adapter._on_update(
        SimpleNamespace(edited_message=None, message_reaction=None, message=stale)
    )
    session.fetch_attachment.assert_not_awaited()
    (event, provenance), kwargs = admit_calls(admit)[-1]
    assert provenance == "recovered"
    assert kwargs == {"attachment": None}
    assert event.payload["attachment"]["unavailable_reason"] == "history_suppressed"


async def test_transient_fetch_failures_retry_then_admit_fetch_exhausted():
    session = SimpleNamespace(
        fetch_attachment=AsyncMock(side_effect=OSError("network down"))
    )
    adapter, admit = build_adapter(
        attachments=attachment_seam(),
        session=session,
    )
    update = SimpleNamespace(
        edited_message=None,
        message_reaction=None,
        message=media_message(document=document(size=None)),
    )
    for _ in range(2):
        with pytest.raises(OSError):
            await adapter._on_update(update)
    assert admit.await_count == 0
    await adapter._on_update(update)
    (event, _), kwargs = admit_calls(admit)[-1]
    assert kwargs == {"attachment": None}
    assert event.payload["attachment"]["unavailable_reason"] == "fetch_exhausted"


async def test_successful_admission_clears_the_retry_ledger():
    session = SimpleNamespace(
        fetch_attachment=AsyncMock(side_effect=[OSError("network down"), b"hello"])
    )
    adapter, admit = build_adapter(
        attachments=attachment_seam(),
        session=session,
    )
    update = SimpleNamespace(
        edited_message=None,
        message_reaction=None,
        message=media_message(document=document(size=None)),
    )
    with pytest.raises(OSError):
        await adapter._on_update(update)
    assert adapter._fetch_attempts == {f"telegram:tg:{PLAIN}:61": 1}
    await adapter._on_update(update)
    assert adapter._fetch_attempts == {}
    (event, _), kwargs = admit_calls(admit)[-1]
    assert kwargs["attachment"].data == b"hello"


async def test_a_full_ledger_evicts_the_oldest_entry_instead_of_resetting():
    session = SimpleNamespace(
        fetch_attachment=AsyncMock(side_effect=OSError("network down"))
    )
    adapter, _ = build_adapter(
        attachments=attachment_seam(),
        session=session,
    )

    def failing_update(message_id):
        return SimpleNamespace(
            edited_message=None,
            message_reaction=None,
            message=media_message(
                message_id=message_id,
                document=document(file_id=f"doc-{message_id}"),
            ),
        )

    for message_id in range(FETCH_ATTEMPT_TRACK_LIMIT):
        with pytest.raises(OSError):
            await adapter._on_update(failing_update(message_id))
    oldest = f"telegram:tg:{PLAIN}:0"
    second = f"telegram:tg:{PLAIN}:1"
    assert len(adapter._fetch_attempts) == FETCH_ATTEMPT_TRACK_LIMIT
    assert adapter._fetch_attempts[oldest] == 1
    # One more transient attempt evicts only the least-recently attempted
    # entry; every other event keeps its own budget.
    with pytest.raises(OSError):
        await adapter._on_update(failing_update(FETCH_ATTEMPT_TRACK_LIMIT))
    assert oldest not in adapter._fetch_attempts
    assert adapter._fetch_attempts[second] == 1
    assert len(adapter._fetch_attempts) == FETCH_ATTEMPT_TRACK_LIMIT


@pytest.mark.sdk
async def test_aiogram_network_errors_retry_and_admission_clears_the_ledger():
    from aiogram.exceptions import TelegramNetworkError

    session = SimpleNamespace(
        fetch_attachment=AsyncMock(
            side_effect=[
                TelegramNetworkError(method=None, message="network down"),
                b"hello",
            ]
        )
    )
    adapter, admit = build_adapter(
        attachments=attachment_seam(),
        session=session,
    )
    update = SimpleNamespace(
        edited_message=None,
        message_reaction=None,
        message=media_message(document=document(size=None)),
    )
    with pytest.raises(TelegramNetworkError):
        await adapter._on_update(update)
    assert adapter._fetch_attempts == {f"telegram:tg:{PLAIN}:61": 1}
    await adapter._on_update(update)
    assert adapter._fetch_attempts == {}
    (event, _), kwargs = admit_calls(admit)[-1]
    assert kwargs["attachment"].data == b"hello"


async def test_non_transport_errors_propagate_outside_the_budget():
    session = SimpleNamespace(
        fetch_attachment=AsyncMock(side_effect=RuntimeError("code bug"))
    )
    adapter, admit = build_adapter(
        attachments=attachment_seam(),
        session=session,
    )
    update = SimpleNamespace(
        edited_message=None,
        message_reaction=None,
        message=media_message(document=document(size=None)),
    )
    with pytest.raises(RuntimeError):
        await adapter._on_update(update)
    admit.assert_not_awaited()
    assert adapter._fetch_attempts == {}


async def test_duplicate_file_message_admission_is_idempotent():
    session = SimpleNamespace(fetch_attachment=AsyncMock(return_value=b"hello"))
    adapter, admit = build_adapter(
        attachments=attachment_seam(),
        session=session,
        admit=AsyncMock(side_effect=DuplicateEventError("telegram:tg:-100:61")),
    )
    # A prior delivery already recorded a fetch attempt; the duplicate
    # admission must retire the ledger entry, not strand it.
    adapter._fetch_attempts = {f"telegram:tg:{PLAIN}:61": 1}
    await adapter._on_update(
        SimpleNamespace(
            edited_message=None,
            message_reaction=None,
            message=media_message(document=document()),
        )
    )
    # The media message reached admission and the duplicate path ran;
    # a dropped message or a stranded attempt entry would fail here.
    admit.assert_awaited_once()
    (event, _), kwargs = admit_calls(admit)[-1]
    assert event.event_id == f"telegram:tg:{PLAIN}:61"
    assert kwargs["attachment"].data == b"hello"
    assert adapter._fetch_attempts == {}


async def test_caption_bodies_and_media_group_facts_ride_the_event():
    session = SimpleNamespace(fetch_attachment=AsyncMock(return_value=b"hello"))
    adapter, admit = build_adapter(
        attachments=attachment_seam(),
        session=session,
    )
    await adapter._on_update(
        SimpleNamespace(
            edited_message=None,
            message_reaction=None,
            message=media_message(
                message_id=62,
                caption="Look at this",
                media_group_id="album-1",
                photo=[
                    media_size(90, 90, "photo-small", file_size=900),
                    media_size(1280, 720, "photo-large", file_size=12345),
                ],
            ),
        )
    )
    (event, _), kwargs = admit_calls(admit)[-1]
    assert event.event_id == f"telegram:tg:{PLAIN}:62"
    assert event.payload["text"] == "Look at this"
    assert event.payload["attachment"]["kind"] == "image"
    assert event.payload["attachment"]["size_bytes"] == 12345
    assert event.metadata.native.data["telegram"]["media_group_id"] == "album-1"
    attachment = kwargs["attachment"]
    assert attachment.data == b"hello"
    assert attachment.declared_size == 12345


async def test_album_members_admit_one_event_each():
    session = SimpleNamespace(fetch_attachment=AsyncMock(side_effect=[b"one", b"two"]))
    adapter, admit = build_adapter(
        attachments=attachment_seam(),
        session=session,
    )
    for message_id in (63, 64):
        await adapter._on_update(
            SimpleNamespace(
                edited_message=None,
                message_reaction=None,
                message=media_message(
                    message_id=message_id,
                    media_group_id="album-1",
                    document=document(file_id=f"doc-{message_id}", filename="a.txt"),
                ),
            )
        )
    assert admit.await_count == 2
    ((first_event, _), first_kwargs), ((second_event, _), second_kwargs) = admit_calls(
        admit
    )
    assert first_event.event_id == f"telegram:tg:{PLAIN}:63"
    assert second_event.event_id == f"telegram:tg:{PLAIN}:64"
    assert first_kwargs["attachment"].data == b"one"
    assert second_kwargs["attachment"].data == b"two"


async def test_stop_race_during_ingress_raises_without_admitting():
    """A session nulled mid-admission refuses without acknowledging.

    The guard raises before the decode runs, so nothing is admitted; the
    poll loop advances its offset only after the callback returns, so the
    update stays pending for redelivery rather than being acknowledged.
    """
    adapter, admit = build_adapter(attachments=attachment_seam(), session=None)
    with pytest.raises(RuntimeError):
        await adapter._on_update(
            SimpleNamespace(
                edited_message=None,
                message_reaction=None,
                message=media_message(document=document()),
            )
        )
    assert admit.await_count == 0


# ---------------------------------------------------------------------------
# Outbound delivery through the seam
# ---------------------------------------------------------------------------


def retained_descriptor(size=5, filename="notes.txt", kind="file"):
    return AttachmentDescriptor(
        kind=kind,
        filename=filename,
        mime_type="text/plain" if kind == "file" else "image/jpeg",
        size_bytes=size,
        content_ref="sha256:" + "a" * 64,
    )


def attachment_payload(descriptor, *, caption="", **extra):
    payload = {"text": caption, "attachment": descriptor.to_payload()}
    payload.update(extra)
    return payload


def render_result(event_id="evt-1", payload=None, *, channel=PLAIN):
    return RenderingResult(
        event_id=event_id,
        target_adapter="tg",
        target_channel=channel,
        payload=(
            attachment_payload(retained_descriptor()) if payload is None else payload
        ),
        metadata={},
    )


def wire_message(message_id=77, chat_id=None):
    """One Bot API message stand-in, as the send methods return it."""
    chat = PLAIN if chat_id is None else chat_id
    return SimpleNamespace(
        chat=SimpleNamespace(id=int(chat)),
        is_topic_message=False,
        message_thread_id=None,
        message_id=message_id,
    )


def sent_message(message_id=77, chat_id=None):
    return SimpleNamespace(
        message=wire_message(message_id, chat_id),
        reply_degraded=False,
    )


def content_seam(size=5):
    async def load_for_event(event_id, content_ref):
        return StoredAttachmentContent(
            content_ref=content_ref, size_bytes=size, data=b"bytes"
        )

    return attachment_seam(content=SimpleNamespace(load_for_event=load_for_event))


def build_fake(*, attachments=None):
    fake = FakeTelegramAdapter("tg", (PLAIN,))
    fake.ctx = AdapterContext(
        adapter_id="tg",
        publish_inbound=AsyncMock(),
        logger=logging.getLogger(__name__),
        clock=lambda: START,
        shutdown_event=asyncio.Event(),
        attachments=attachments,
    )
    fake._mark_started(fake.ctx)
    return fake


def test_delivery_gate_requires_a_retained_descriptor():
    unavailable = AttachmentDescriptor(
        kind="file", filename="notes.txt", unavailable_reason="oversized"
    )
    with pytest.raises(AdapterPermanentError):
        delivery_attachment(render_result(payload=attachment_payload(unavailable)))
    with pytest.raises(AdapterPermanentError):
        delivery_attachment(
            render_result(
                payload={
                    "text": "",
                    "attachment": retained_descriptor().to_payload(),
                    "surprise": True,
                }
            )
        )


def test_delivery_gate_bounds_the_caption():
    with pytest.raises(AdapterPermanentError):
        delivery_attachment(
            render_result(
                payload=attachment_payload(
                    retained_descriptor(), caption="x" * (CAPTION_CHARS_LIMIT + 1)
                )
            )
        )


def test_delivery_gate_bounds_the_degraded_caption():
    # The missing-target re-send composes the reply fallback into the
    # caption, so the combined form must fit the caption bound too.
    with pytest.raises(AdapterPermanentError):
        delivery_attachment(
            render_result(
                payload=attachment_payload(
                    retained_descriptor(),
                    caption="x" * CAPTION_CHARS_LIMIT,
                    reply_native_ref="12",
                    reply_fallback_text="quote",
                )
            )
        )
    descriptor, caption, reply, fallback = delivery_attachment(
        render_result(
            payload=attachment_payload(
                retained_descriptor(),
                caption="x" * (CAPTION_CHARS_LIMIT - 21),
                reply_native_ref="12",
                reply_fallback_text="quote",
            )
        )
    )
    assert descriptor.retained
    assert caption == "x" * (CAPTION_CHARS_LIMIT - 21)
    assert reply == 12
    assert fallback == "quote"


async def test_deliver_sends_retained_bytes_through_the_seam():
    content = SimpleNamespace(
        load_for_event=AsyncMock(
            side_effect=lambda event_id, ref: StoredAttachmentContent(
                content_ref=ref, size_bytes=5, data=b"bytes"
            )
        )
    )
    seam = attachment_seam(content=content)
    session = SimpleNamespace(send_attachment=AsyncMock(return_value=sent_message()))
    adapter, _ = build_adapter(attachments=seam, session=session)
    result = await adapter.deliver(render_result())
    content.load_for_event.assert_awaited_once_with("evt-1", "sha256:" + "a" * 64)
    session.send_attachment.assert_awaited_once()
    assert session.send_attachment.await_args.args[:2] == (int(PLAIN), None)
    descriptor_arg = session.send_attachment.await_args.args[2]
    assert descriptor_arg.content_ref == "sha256:" + "a" * 64
    assert session.send_attachment.await_args.args[3] == b"bytes"
    assert session.send_attachment.await_args.args[4] == ""
    assert session.send_attachment.await_args.kwargs == {"timeout_seconds": 60.0}
    assert result.native_message_id == "77"
    assert result.confirmation_level == "remote_service"


async def test_deliver_carries_the_reply_fallback_to_the_wire():
    content = SimpleNamespace(
        load_for_event=AsyncMock(
            side_effect=lambda event_id, ref: StoredAttachmentContent(
                content_ref=ref, size_bytes=5, data=b"bytes"
            )
        )
    )
    seam = attachment_seam(content=content)
    session = SimpleNamespace(send_attachment=AsyncMock(return_value=sent_message()))
    adapter, _ = build_adapter(attachments=seam, session=session)
    payload = attachment_payload(
        retained_descriptor(),
        caption="cap",
        reply_native_ref="12",
        reply_fallback_text="quote",
    )
    await adapter.deliver(render_result(payload=payload))
    args = session.send_attachment.await_args.args
    assert args[5] == 12
    assert args[6] == "quote"


def real_signature_session():
    """Bind the real send_attachment to a recording bot stand-in.

    An AsyncMock binds any call shape, so a caller that omits the
    required keyword-only ``timeout_seconds`` would pass silently; the
    real binding raises TypeError the moment the caller and the session
    signature diverge.
    """
    from medre.adapters.telegram.session import TelegramSession

    bot = SimpleNamespace(
        send_document=AsyncMock(return_value=wire_message()),
        send_photo=AsyncMock(return_value=wire_message()),
    )
    session = SimpleNamespace(bot=bot)
    session._reply_parameters = MethodType(TelegramSession._reply_parameters, session)
    session.send_attachment = MethodType(TelegramSession.send_attachment, session)
    return session


@pytest.mark.sdk
async def test_deliver_sends_through_the_real_session_signature():
    session = real_signature_session()
    adapter, _ = build_adapter(attachments=content_seam(), session=session)
    result = await adapter.deliver(render_result())
    session.bot.send_document.assert_awaited_once()
    assert session.bot.send_document.await_args.kwargs["request_timeout"] == 60
    assert result.native_message_id == "77"
    assert result.confirmation_level == "remote_service"


async def test_deliver_holds_one_transfer_permit_across_load_and_send():
    held = {}

    async def load_for_event(event_id, content_ref):
        held["permits_free"] = seam.permits._semaphore._value
        return StoredAttachmentContent(
            content_ref=content_ref, size_bytes=5, data=b"bytes"
        )

    seam = attachment_seam(content=SimpleNamespace(load_for_event=load_for_event))
    session = SimpleNamespace(send_attachment=AsyncMock(return_value=sent_message()))
    adapter, _ = build_adapter(attachments=seam, session=session)
    await adapter.deliver(render_result())
    assert held["permits_free"] == 0
    assert seam.permits._semaphore._value == 1


async def test_deliver_transfer_deadline_is_transient():
    async def slow_load(event_id, content_ref):
        await asyncio.sleep(0.2)
        raise AssertionError("the deadline must cancel the load")

    policy = AttachmentPolicyState(
        enabled=True, max_attachment_bytes=TEN_MIB, transfer_timeout_seconds=0.05
    )
    seam = AttachmentRuntimeSeam(
        policy=policy,
        permits=AttachmentTransferPermits(
            max_concurrent=1, acquire_timeout_seconds=1.0
        ),
        content=SimpleNamespace(load_for_event=slow_load),
    )
    session = SimpleNamespace(send_attachment=AsyncMock())
    adapter, _ = build_adapter(attachments=seam, session=session)
    # AdapterPermanentError subclasses AdapterSendError, so the raised
    # class alone would accept a terminal misclassification; the load
    # deadline must stay retryable.
    with pytest.raises(AdapterSendError) as error:
        await adapter.deliver(render_result())
    assert error.value.transient is True
    session.send_attachment.assert_not_awaited()


async def test_deliver_transfer_deadline_during_send_is_permanent():
    """A deadline that cuts the upload itself leaves acceptance unknown.

    Telegram may have accepted the upload before the cancellation, so
    core must not replay the attempt: the failure stays terminal even
    though the same deadline is transient while only the load runs.
    """

    async def slow_send(*args, **kwargs):
        await asyncio.sleep(0.2)
        raise AssertionError("the deadline must cancel the upload")

    policy = AttachmentPolicyState(
        enabled=True, max_attachment_bytes=TEN_MIB, transfer_timeout_seconds=0.05
    )
    seam = AttachmentRuntimeSeam(
        policy=policy,
        permits=AttachmentTransferPermits(
            max_concurrent=1, acquire_timeout_seconds=1.0
        ),
        content=SimpleNamespace(
            load_for_event=AsyncMock(
                side_effect=lambda event_id, ref: StoredAttachmentContent(
                    content_ref=ref, size_bytes=5, data=b"bytes"
                )
            )
        ),
    )
    session = SimpleNamespace(send_attachment=AsyncMock(side_effect=slow_send))
    adapter, _ = build_adapter(attachments=seam, session=session)
    with pytest.raises(AdapterPermanentError):
        await adapter.deliver(render_result())


async def test_deliver_cancellation_before_the_upload_stays_replayable():
    """A cancellation during the load sent nothing and must stay replayable.

    No terminal "acceptance unknown" feedback may reach the checkpoint
    while only the permit or the load was interrupted.
    """

    async def cancelled_load(event_id, content_ref):
        raise asyncio.CancelledError

    seam = attachment_seam(content=SimpleNamespace(load_for_event=cancelled_load))
    session = SimpleNamespace(send_attachment=AsyncMock())
    adapter, _ = build_adapter(attachments=seam, session=session)
    with pytest.raises(asyncio.CancelledError):
        await adapter.deliver(render_result())
    session.send_attachment.assert_not_awaited()


class StalledContent:
    """Retained content whose load blocks in a worker past any deadline."""

    def __init__(self, inner, started, release):
        self.inner = inner
        self.started = started
        self.release = release

    async def load_for_event(self, event_id, content_ref):
        await asyncio.to_thread(self._stall)
        return await self.inner.load_for_event(event_id, content_ref)

    def _stall(self):
        self.started.set()
        self.release.wait(5.0)


async def test_deliver_deadline_keeps_the_permit_until_the_load_stops():
    """A stalled retained load past the deadline still counts against the cap."""
    started = threading.Event()
    release = threading.Event()
    content = StalledContent(content_seam(), started, release)
    policy = AttachmentPolicyState(
        enabled=True, max_attachment_bytes=TEN_MIB, transfer_timeout_seconds=0.05
    )
    seam = AttachmentRuntimeSeam(
        policy=policy,
        permits=AttachmentTransferPermits(
            max_concurrent=1, acquire_timeout_seconds=1.0
        ),
        content=content,
    )
    session = SimpleNamespace(send_attachment=AsyncMock(return_value=sent_message()))
    adapter, _ = build_adapter(attachments=seam, session=session)
    start = time.monotonic()
    with pytest.raises(AdapterSendError, match="deadline"):
        await adapter.deliver(render_result())
    # The configured deadline surfaces well below the simulated load; the
    # load itself is still draining in its worker.
    assert time.monotonic() - start < 1.0
    assert await asyncio.to_thread(started.wait, 5.0)
    # The permit stays held while the load runs: no replacement transfer
    # can start in its place.
    with pytest.raises(AttachmentTransferPermitTimeoutError):
        async with seam.permits.acquire():
            pass
    release.set()
    deadline = time.monotonic() + 5.0
    while True:
        try:
            async with seam.permits.acquire():
                break
        except AttachmentTransferPermitTimeoutError:
            # A permit that never returns is a leak the loop must report,
            # not spin on forever.
            assert (
                time.monotonic() < deadline
            ), "the reaper never released the transfer permit"
            await asyncio.sleep(0.05)


async def test_deliver_cancellation_keeps_the_load_permit():
    """A cancelled delivery hands the load's permit to the reaper."""
    started = threading.Event()
    release = threading.Event()
    content = StalledContent(content_seam(), started, release)
    seam = attachment_seam(content=content)
    session = SimpleNamespace(send_attachment=AsyncMock(return_value=sent_message()))
    adapter, _ = build_adapter(attachments=seam, session=session)
    delivery = asyncio.ensure_future(adapter.deliver(render_result()))
    assert await asyncio.to_thread(started.wait, 5.0)
    delivery.cancel()
    with pytest.raises(asyncio.CancelledError):
        await delivery
    # The shielded load keeps running, and its permit keeps counting.
    with pytest.raises(AttachmentTransferPermitTimeoutError):
        async with seam.permits.acquire():
            pass
    release.set()
    deadline = time.monotonic() + 5.0
    while True:
        try:
            async with seam.permits.acquire():
                break
        except AttachmentTransferPermitTimeoutError:
            assert time.monotonic() < deadline, "permit leaked after cancel"
            await asyncio.sleep(0.05)


async def test_unavailable_content_refuses_delivery_permanently():
    def make_content(reason):
        return SimpleNamespace(
            load_for_event=AsyncMock(
                side_effect=AttachmentContentUnavailableError("nope", reason=reason)
            )
        )

    for reason in ("policy_disabled", "content_missing", "integrity_failed"):
        seam = attachment_seam(content=make_content(reason))
        session = SimpleNamespace(send_attachment=AsyncMock())
        adapter, _ = build_adapter(attachments=seam, session=session)
        with pytest.raises(AdapterPermanentError):
            await adapter.deliver(render_result())
        session.send_attachment.assert_not_awaited()


async def test_delivery_without_the_runtime_seam_refuses_permanently():
    session = SimpleNamespace(send_attachment=AsyncMock())
    adapter, _ = build_adapter(attachments=None, session=session)
    with pytest.raises(AdapterPermanentError):
        await adapter.deliver(render_result())
    session.send_attachment.assert_not_awaited()


async def test_delivery_scope_mismatch_refuses_permanently():
    seam = content_seam()
    session = SimpleNamespace(
        send_attachment=AsyncMock(
            return_value=sent_message(message_id=77, chat_id=-999)
        )
    )
    adapter, _ = build_adapter(attachments=seam, session=session)
    with pytest.raises(AdapterPermanentError):
        await adapter.deliver(render_result())


async def test_delivery_with_disabled_policy_refuses_before_any_load():
    """A disabled runtime policy refuses the delivery before any transfer.

    Storage verifies the association and integrity of a load but carries
    no enabled flag and no budget of its own, so a permissive content
    loader must never substitute for the policy snapshot.
    """
    content = SimpleNamespace(
        load_for_event=AsyncMock(
            side_effect=lambda event_id, ref: StoredAttachmentContent(
                content_ref=ref, size_bytes=5, data=b"bytes"
            )
        )
    )
    seam = attachment_seam(enabled=False, content=content)
    session = SimpleNamespace(send_attachment=AsyncMock(return_value=sent_message()))
    adapter, _ = build_adapter(attachments=seam, session=session)
    with pytest.raises(AdapterPermanentError):
        await adapter.deliver(render_result())
    content.load_for_event.assert_not_awaited()
    session.send_attachment.assert_not_awaited()


async def test_delivery_refuses_stored_content_over_the_current_budget():
    """Stored content the shrunk budget no longer fits never reaches wire.

    The load re-measures its verified bytes against the current policy
    snapshot before the upload starts, so the outcome is a permanent,
    deterministic refusal — never an unknown-acceptance replay.
    """
    content = SimpleNamespace(
        load_for_event=AsyncMock(
            side_effect=lambda event_id, ref: StoredAttachmentContent(
                content_ref=ref, size_bytes=6, data=b"bigger"
            )
        )
    )
    seam = attachment_seam(max_attachment_bytes=5, content=content)
    session = SimpleNamespace(send_attachment=AsyncMock(return_value=sent_message()))
    adapter, _ = build_adapter(attachments=seam, session=session)
    with pytest.raises(AdapterPermanentError) as error:
        await adapter.deliver(render_result())
    assert "budget" in str(error.value)
    session.send_attachment.assert_not_awaited()


async def test_delivery_at_the_exact_budget_cap_succeeds():
    content = SimpleNamespace(
        load_for_event=AsyncMock(
            side_effect=lambda event_id, ref: StoredAttachmentContent(
                content_ref=ref, size_bytes=5, data=b"bytes"
            )
        )
    )
    seam = attachment_seam(max_attachment_bytes=5, content=content)
    session = SimpleNamespace(send_attachment=AsyncMock(return_value=sent_message()))
    adapter, _ = build_adapter(attachments=seam, session=session)
    result = await adapter.deliver(render_result())
    session.send_attachment.assert_awaited_once()
    assert result.native_message_id == "77"


# ---------------------------------------------------------------------------
# Fake parity
# ---------------------------------------------------------------------------


async def test_fake_delivers_retained_attachments_through_the_seam():
    content = SimpleNamespace(
        load_for_event=AsyncMock(
            side_effect=lambda event_id, ref: StoredAttachmentContent(
                content_ref=ref, size_bytes=5, data=b"bytes"
            )
        )
    )
    fake = build_fake(attachments=attachment_seam(content=content))
    result = await fake.deliver(
        render_result(payload=attachment_payload(retained_descriptor(), caption="doc"))
    )
    content.load_for_event.assert_awaited_once()
    assert fake.sent_attachments == [
        (int(PLAIN), None, "file", "notes.txt", 5, "document")
    ]
    assert result.native_message_id == "1"
    assert result.native_channel_id == PLAIN


async def test_fake_records_the_wire_method_the_real_session_would_call():
    """The photo/document choice rides the shared eligibility helper.

    Under the same descriptor and byte conditions the real session routes
    through ``sendPhoto``/``sendDocument``, so the fake records the same
    wire method: a within-limits image as a photo, an image the source
    never dimensioned — and one past the sendPhoto byte ceiling — as a
    document, which preserves the bytes exactly.
    """
    ref = "sha256:" + "a" * 64
    content = SimpleNamespace(
        load_for_event=AsyncMock(
            side_effect=[
                StoredAttachmentContent(content_ref=ref, size_bytes=3, data=b"png"),
                StoredAttachmentContent(content_ref=ref, size_bytes=3, data=b"png"),
                StoredAttachmentContent(
                    content_ref=ref,
                    size_bytes=PHOTO_MAX_BYTES + 1,
                    data=b"x" * (PHOTO_MAX_BYTES + 1),
                ),
            ]
        )
    )
    fake = build_fake(
        attachments=attachment_seam(
            # The photo/document choice is independent of the runtime
            # budget, so the cap clears the sendPhoto byte ceiling.
            max_attachment_bytes=PHOTO_MAX_BYTES + 1024,
            content=content,
        )
    )

    def image_payload(**extra):
        descriptor = AttachmentDescriptor(
            kind="image",
            filename="pic.jpg",
            mime_type="image/jpeg",
            size_bytes=extra.pop("size_bytes", 3),
            content_ref="sha256:" + "a" * 64,
            **extra,
        )
        return attachment_payload(descriptor)

    await fake.deliver(render_result(payload=image_payload(width=100, height=60)))
    await fake.deliver(render_result(payload=image_payload()))
    await fake.deliver(
        render_result(
            payload=image_payload(width=100, height=60, size_bytes=PHOTO_MAX_BYTES + 1)
        )
    )
    assert [record[5] for record in fake.sent_attachments] == [
        "photo",
        "document",
        "document",
    ]
    # The recorded byte length is the measured stored length every time,
    # not the declared size.
    assert [record[4] for record in fake.sent_attachments] == [
        3,
        3,
        PHOTO_MAX_BYTES + 1,
    ]


async def test_fake_records_the_shared_upload_name_fallback():
    """An undeclared filename falls back exactly as the wire upload would."""

    async def load(event_id, content_ref):
        return StoredAttachmentContent(content_ref=content_ref, size_bytes=1, data=b"x")

    seam = attachment_seam(content=SimpleNamespace(load_for_event=load))
    fake = build_fake(attachments=seam)

    def unnamed_payload(kind):
        descriptor = AttachmentDescriptor(
            kind=kind,
            mime_type="application/octet-stream" if kind == "file" else "image/jpeg",
            size_bytes=1,
            content_ref="sha256:" + "a" * 64,
        )
        return attachment_payload(descriptor)

    await fake.deliver(render_result(payload=unnamed_payload("image")))
    await fake.deliver(render_result(payload=unnamed_payload("file")))
    assert [record[3] for record in fake.sent_attachments] == [
        "image.jpg",
        "attachment",
    ]


async def test_fake_holds_one_transfer_permit_across_the_load():
    held = {}

    async def load_for_event(event_id, content_ref):
        held["permits_free"] = seam.permits._semaphore._value
        return StoredAttachmentContent(
            content_ref=content_ref, size_bytes=5, data=b"bytes"
        )

    seam = attachment_seam(content=SimpleNamespace(load_for_event=load_for_event))
    fake = build_fake(attachments=seam)
    await fake.deliver(render_result())
    assert held["permits_free"] == 0
    assert seam.permits._semaphore._value == 1


async def test_fake_permit_refusal_is_transient_and_records_nothing():
    """A refused permit classifies like the real adapter and commits nothing."""
    seam = attachment_seam()
    seam.permits.close()
    fake = build_fake(attachments=seam)
    with pytest.raises(AdapterSendError) as error:
        await fake.deliver(render_result())
    assert error.value.transient is True
    assert fake.sent_attachments == []


def test_fake_rejects_an_unparseable_allowlist_at_construction():
    # The real adapter validates every allowlist address at configuration
    # time; the fake refuses the same scope at construction instead of
    # failing a delivery with a raw parser error later.
    with pytest.raises(ValueError):
        FakeTelegramAdapter("tg", ("not-an-address",))


async def test_fake_transfer_deadline_is_transient():
    async def slow_load(event_id, content_ref):
        await asyncio.sleep(0.2)
        raise AssertionError("the deadline must cancel the load")

    policy = AttachmentPolicyState(
        enabled=True, max_attachment_bytes=TEN_MIB, transfer_timeout_seconds=0.05
    )
    seam = AttachmentRuntimeSeam(
        policy=policy,
        permits=AttachmentTransferPermits(
            max_concurrent=1, acquire_timeout_seconds=1.0
        ),
        content=SimpleNamespace(load_for_event=slow_load),
    )
    fake = build_fake(attachments=seam)
    with pytest.raises(AdapterSendError) as error:
        await fake.deliver(render_result())
    assert error.value.transient is True
    # The deadline cancelled the load, so the fake recorded no attachment.
    assert fake.sent_attachments == []


async def test_fake_refuses_unavailable_descriptors_and_foreign_payloads():
    unavailable = AttachmentDescriptor(
        kind="file", filename="notes.txt", unavailable_reason="oversized"
    )
    fake = build_fake(attachments=content_seam())
    with pytest.raises(AdapterPermanentError):
        await fake.deliver(render_result(payload=attachment_payload(unavailable)))
    with pytest.raises(AdapterPermanentError):
        await fake.deliver(
            render_result(payload={"text": "", "attachment": {}, "x": 1})
        )
    # Every refusal above raised before the transaction could commit.
    assert fake.sent_attachments == []


async def test_fake_delivery_requires_the_runtime_seam():
    fake = build_fake(attachments=None)
    with pytest.raises(AdapterPermanentError):
        await fake.deliver(render_result())
    assert fake.sent_attachments == []


async def test_fake_disabled_policy_refuses_before_any_load():
    content = SimpleNamespace(
        load_for_event=AsyncMock(
            side_effect=lambda event_id, ref: StoredAttachmentContent(
                content_ref=ref, size_bytes=5, data=b"bytes"
            )
        )
    )
    seam = attachment_seam(enabled=False, content=content)
    fake = build_fake(attachments=seam)
    with pytest.raises(AdapterPermanentError):
        await fake.deliver(render_result())
    content.load_for_event.assert_not_awaited()
    assert fake.sent_attachments == []


async def test_fake_refuses_stored_content_over_the_current_budget():
    content = SimpleNamespace(
        load_for_event=AsyncMock(
            side_effect=lambda event_id, ref: StoredAttachmentContent(
                content_ref=ref, size_bytes=6, data=b"bigger"
            )
        )
    )
    seam = attachment_seam(max_attachment_bytes=5, content=content)
    fake = build_fake(attachments=seam)
    with pytest.raises(AdapterPermanentError):
        await fake.deliver(render_result())
    assert fake.sent_attachments == []


async def test_fake_at_the_exact_budget_cap_records():
    content = SimpleNamespace(
        load_for_event=AsyncMock(
            side_effect=lambda event_id, ref: StoredAttachmentContent(
                content_ref=ref, size_bytes=5, data=b"bytes"
            )
        )
    )
    seam = attachment_seam(max_attachment_bytes=5, content=content)
    fake = build_fake(attachments=seam)
    await fake.deliver(render_result())
    assert fake.sent_attachments == [
        (int(PLAIN), None, "file", "notes.txt", 5, "document")
    ]


def test_fake_makes_declared_and_unavailable_file_events():
    fake = build_fake()
    declared = fake.make_file_event(
        filename="notes.txt", size_bytes=320, caption="here"
    )
    assert declared.event_kind == EventKind.MESSAGE_FILE
    assert declared.payload["attachment"] == {
        "kind": "file",
        "filename": "notes.txt",
        "size_bytes": 320,
    }
    assert declared.payload["text"] == "here"
    unavailable = fake.make_file_event(
        filename="notes.txt", size_bytes=320, unavailable_reason="policy_disabled"
    )
    assert unavailable.payload["attachment"]["unavailable_reason"] == "policy_disabled"
    assert "content_ref" not in unavailable.payload["attachment"]
