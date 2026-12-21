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
from medre.core.contracts.typing import TypingTarget, TypingUpdate
from medre.core.events.canonical import NativeRef
from medre.core.ingress.types import AdmissionResult
from medre.core.rendering.renderer import RenderingResult

from medre.adapters.telegram.adapter import TelegramAdapter
from medre.adapters.telegram.config import TelegramConfig

pytestmark = pytest.mark.sdk
CHAT = -1001234567890
TOPIC = 42
ADDRESS = f"{CHAT}/{TOPIC}"
PLAIN = str(CHAT)


@pytest.fixture
def bot(monkeypatch):
    from medre.adapters.telegram import session

    async def no_stream(url=None, timeout=30, chunk_size=65536, raise_for_status=True):
        return
        yield b""

    fake = SimpleNamespace(
        token="example-secret",
        get_me=AsyncMock(return_value=SimpleNamespace(id=99)),
        get_webhook_info=AsyncMock(return_value=SimpleNamespace(url="")),
        get_updates=AsyncMock(side_effect=lambda **_: None),
        send_message=AsyncMock(),
        send_chat_action=AsyncMock(),
        set_message_reaction=AsyncMock(),
        get_file=AsyncMock(),
        send_document=AsyncMock(),
        send_photo=AsyncMock(),
        session=SimpleNamespace(
            close=AsyncMock(),
            api=SimpleNamespace(
                file_url=lambda token, path: f"https://file.example/{path}"
            ),
            stream_content=no_stream,
        ),
    )
    monkeypatch.setattr(session, "Bot", lambda _token: fake)
    return fake


def media_update(
    update_id, *, chat=PLAIN, topic=None, caption=None, document=None, photo=None
):
    from aiogram.types import Update

    message = {
        "message_id": update_id,
        "chat": {"id": chat, "type": "supergroup"},
        "date": int(datetime.now(UTC).timestamp()),
        "from": {"id": 13, "is_bot": False, "first_name": "Example sender"},
        "is_topic_message": topic is not None,
        "message_thread_id": topic,
    }
    if caption is not None:
        message["caption"] = caption
    if document is not None:
        message["document"] = document
    if photo is not None:
        message["photo"] = photo
    return Update.model_validate({"update_id": update_id, "message": message})


DOCUMENT_WIRE = {
    "file_name": "notes.txt",
    "mime_type": "text/plain",
    "file_size": 5,
    "file_id": "doc-file-id",
    "file_unique_id": "unique-doc",
}


def attachment_seam_sdk(max_bytes=1_048_576):
    from medre.core.ingress import (
        AttachmentPolicyState,
        AttachmentRuntimeSeam,
        AttachmentTransferPermits,
    )

    return AttachmentRuntimeSeam(
        policy=AttachmentPolicyState(
            enabled=True,
            max_attachment_bytes=max_bytes,
            transfer_timeout_seconds=5.0,
        ),
        permits=AttachmentTransferPermits(
            max_concurrent=1, acquire_timeout_seconds=1.0
        ),
        content=AsyncMock(),
    )


def telegram_file(path="documents/file_1.txt"):
    from aiogram.types import File

    return File(
        file_id="doc-file-id",
        file_unique_id="unique-doc",
        file_size=5,
        file_path=path,
    )


def context(**kwargs):
    kwargs.setdefault("clock", lambda: datetime.now(UTC))
    return AdapterContext(
        adapter_id="telegram_bridge",
        publish_inbound=AsyncMock(),
        logger=logging.getLogger(__name__),
        shutdown_event=asyncio.Event(),
        **kwargs,
    )


def update(
    update_id,
    *,
    chat=CHAT,
    topic=TOPIC,
    sender=13,
    bot=False,
    kind="supergroup",
    reply_to=None,
    external_reply=None,
    edited=False,
    text="Example text",
    message_id=None,
    edited_at=None,
):
    from aiogram.types import Update

    date = int(datetime.now(UTC).timestamp()) if edited_at is None else edited_at
    message = {
        "message_id": update_id if message_id is None else message_id,
        "chat": {"id": chat, "type": kind},
        "date": date,
        "from": {"id": sender, "is_bot": bot, "first_name": "Example sender"},
        "text": text,
        "is_topic_message": topic is not None,
        "message_thread_id": topic,
    }
    if edited:
        message["edit_date"] = date
    if reply_to is not None:
        message["reply_to_message"] = {
            "message_id": reply_to,
            "chat": {"id": chat, "type": kind},
            "date": int(datetime.now(UTC).timestamp()),
            "is_topic_message": topic is not None,
            "message_thread_id": topic,
        }
    if external_reply is not None:
        message["external_reply"] = {
            "origin": {
                "type": "user",
                "date": int(datetime.now(UTC).timestamp()),
                "sender_user": {
                    "id": 21,
                    "is_bot": False,
                    "first_name": "Other sender",
                },
            },
            "chat": {"id": chat, "type": kind},
            "message_id": external_reply,
        }
    key = "edited_message" if edited else "message"
    return Update.model_validate({"update_id": update_id, key: message})


def reaction_update(
    update_id,
    *,
    chat=CHAT,
    message_id=31,
    actor=21,
    new=("👍",),
    old=(),
    user=True,
    actor_chat_title=None,
    is_forum=None,
):
    from aiogram.types import Update

    def entry(spec):
        if spec == "custom":
            return {"type": "custom_emoji", "custom_emoji_id": "456"}
        return {"type": "emoji", "emoji": spec}

    chat_payload = {"id": chat, "type": "supergroup"}
    if is_forum is not None:
        chat_payload["is_forum"] = is_forum
    payload = {
        "chat": chat_payload,
        "message_id": message_id,
        "date": int(datetime.now(UTC).timestamp()),
        "old_reaction": [entry(spec) for spec in old],
        "new_reaction": [entry(spec) for spec in new],
    }
    if actor_chat_title is not None:
        payload["actor_chat"] = {
            "id": -1009999,
            "type": "supergroup",
            "title": actor_chat_title,
        }
    elif user:
        payload["user"] = {"id": actor, "is_bot": False, "first_name": "Reactor"}
    return Update.model_validate({"update_id": update_id, "message_reaction": payload})


async def admit_updates(bot, *updates, allowlist=(ADDRESS,)):
    """Poll one batch through the real session into the admission sink."""
    from medre.core.ingress.types import AdmissionResult

    blocked = asyncio.Event()
    admitted = []

    async def poll(*, timeout, **_):
        if timeout == 1:
            return list(updates)
        blocked.set()
        await asyncio.Event().wait()

    bot.get_updates.side_effect = poll

    async def admit(event, provenance, *, attachment=None):
        admitted.append(event)
        return AdmissionResult(event.event_id, True, provenance, "pending")

    adapter = TelegramAdapter(
        TelegramConfig("telegram_bridge", allowlist, "example-secret")
    )
    await adapter.start(context(admit_inbound=admit))
    try:
        async with asyncio.timeout(4):
            await blocked.wait()
    finally:
        await adapter.stop()
    return admitted


async def test_inbound_edit_carries_distinct_edit_identity(bot):
    import hashlib

    admitted = await admit_updates(bot, update(31, edited=True, text="Corrected"))
    assert len(admitted) == 1
    event = admitted[0]
    digest = hashlib.sha256(b"Corrected").hexdigest()[:8]
    epoch = event.timestamp.timestamp()
    assert event.event_id == (
        f"telegram:telegram_bridge:{CHAT}:31:edit:{int(epoch)}:{digest}"
    )
    assert event.event_kind == "message.edited"
    assert event.payload == {"text": "Corrected"}
    assert event.source_native_ref is None
    assert event.source_channel_id == ADDRESS
    assert len(event.relations) == 1
    relation = event.relations[0]
    assert relation.relation_type == "edit"
    assert relation.target_event_id is None
    assert relation.target_fact is None
    assert relation.target_native_ref == NativeRef(
        "telegram_bridge", str(CHAT), "31", None
    )


async def test_redelivered_edits_map_to_one_event_id(bot):
    # A redelivery is the same wire update, so both polls carry the edit
    # date the sender stamped and the derived identity is equal by
    # construction rather than by two clock reads landing in one second.
    edited_at = int(datetime.now(UTC).timestamp())
    first = await admit_updates(
        bot, update(31, edited=True, text="Corrected", edited_at=edited_at)
    )
    replay = await admit_updates(
        bot, update(31, edited=True, text="Corrected", edited_at=edited_at)
    )
    assert len(first) == len(replay) == 1
    assert first[0].event_id == replay[0].event_id


async def test_same_second_edits_of_one_message_stay_distinct(bot):
    import hashlib

    second = int(datetime.now(UTC).timestamp())
    admitted = await admit_updates(
        bot,
        update(61, edited=True, text="Corrected", message_id=31, edited_at=second),
        update(62, edited=True, text="Other", message_id=31, edited_at=second),
    )
    assert len(admitted) == 2
    # Both edits describe the same message in the same epoch second: the
    # body hash keeps their derived identities distinct.
    for event, body in zip(admitted, ("Corrected", "Other"), strict=True):
        digest = hashlib.sha256(body.encode()).hexdigest()[:8]
        assert event.event_id == (
            f"telegram:telegram_bridge:{CHAT}:31:edit:{second}:{digest}"
        )
        assert event.relations[0].target_native_ref == NativeRef(
            "telegram_bridge", str(CHAT), "31", None
        )


async def test_edit_gates_drop_unrepresentable_updates(bot):
    admitted = await admit_updates(
        bot,
        update(33, edited=True, text=""),
        update(34, edited=True, sender=99),
        update(35, edited=True, chat=CHAT + 1),
    )
    assert admitted == []


async def test_inbound_emoji_reactions_become_canonical_reaction_events(bot):
    admitted = await admit_updates(
        bot,
        reaction_update(41, message_id=31, new=("👍", "🔥"), is_forum=False),
        allowlist=(PLAIN,),
    )
    assert len(admitted) == 2
    for event, emoji in zip(admitted, ("👍", "🔥"), strict=True):
        assert event.event_kind == "message.reacted"
        assert event.event_id == (
            f"telegram:telegram_bridge:{CHAT}:31:reaction:21:{emoji}"
        )
        assert event.payload == {"text": ""}
        assert event.source_native_ref is None
        # A reaction update names only the chat: Telegram carries no topic
        # identity for reactions, so the channel stays bare.
        assert event.source_channel_id == str(CHAT)
        assert len(event.relations) == 1
        relation = event.relations[0]
        assert relation.relation_type == "reaction"
        assert relation.key == emoji
        assert relation.target_event_id is None
        assert relation.target_fact is None
        assert relation.target_native_ref == NativeRef(
            "telegram_bridge", str(CHAT), "31", None
        )
    actor = admitted[0].metadata.native.data["telegram"]
    assert actor["author_id"] == "21"


async def test_reaction_subscription_requests_the_reaction_update_type(bot):
    blocked = asyncio.Event()

    async def poll(*, timeout, **_):
        if timeout == 1:
            return []
        blocked.set()
        await asyncio.Event().wait()

    bot.get_updates.side_effect = poll
    adapter = TelegramAdapter(
        TelegramConfig("telegram_bridge", (ADDRESS,), "example-secret")
    )
    await adapter.start(context(admit_inbound=AsyncMock()))
    try:
        request = bot.get_updates.await_args_list[0]
        assert request.kwargs["allowed_updates"] == [
            "message",
            "edited_message",
            "message_reaction",
        ]
    finally:
        await adapter.stop()


async def test_reaction_decodes_skip_unrepresentable_and_removed_entries(bot):
    admitted = await admit_updates(
        bot,
        reaction_update(41, new=("👍", "custom"), old=(), is_forum=False),
        reaction_update(42, new=(), old=("🔥",)),
        # A malformed or prose-shaped key never enters canonical state.
        reaction_update(
            43, message_id=32, new=("👍", "\x07", "like", "x" * 65), is_forum=False
        ),
        allowlist=(PLAIN,),
    )
    assert len(admitted) == 2
    assert [event.relations[0].key for event in admitted] == ["👍", "👍"]


async def test_reactions_admit_only_bare_chat_routes_and_known_actors(bot):
    admitted = await admit_updates(
        bot,
        reaction_update(41),
        reaction_update(42, user=False),
        allowlist=(ADDRESS,),
    )
    # A topic-only route cannot scope a reaction (the update carries no
    # topic), and an update with neither actor form stays undecoded.
    assert admitted == []
    attributed = await admit_updates(
        bot,
        reaction_update(
            43, user=False, actor_chat_title="Workshop crew", is_forum=False
        ),
        allowlist=(PLAIN,),
    )
    assert len(attributed) == 1
    actor = attributed[0].metadata.native.data["telegram"]
    assert actor["author_id"] == "-1009999"
    assert actor["author_name"] == "Workshop crew"


async def test_redelivered_reactions_map_to_one_event_id(bot):
    first = await admit_updates(
        bot, reaction_update(41, message_id=31, is_forum=False), allowlist=(PLAIN,)
    )
    replay = await admit_updates(
        bot, reaction_update(41, message_id=31, is_forum=False), allowlist=(PLAIN,)
    )
    assert len(first) == len(replay) == 1
    assert first[0].event_id == replay[0].event_id


async def test_reactions_deny_unproven_forum_scope(bot):
    # A reaction update names only the chat, so the target scope must be
    # proven before admission: a forum chat denies, a supergroup denies
    # unless is_forum is proven False (an omitted field is not proof), and
    # a chat carrying any topic-scoped allowlist entry denies even next to
    # a bare-chat entry.
    denied = await admit_updates(
        bot,
        reaction_update(41, is_forum=True),
        reaction_update(42, is_forum=None),
        allowlist=(PLAIN,),
    )
    assert denied == []
    mixed = await admit_updates(
        bot,
        reaction_update(43, is_forum=False),
        allowlist=(PLAIN, f"{PLAIN}/{TOPIC}"),
    )
    assert mixed == []
    admitted = await admit_updates(
        bot, reaction_update(44, is_forum=False), allowlist=(PLAIN,)
    )
    assert len(admitted) == 1
    assert admitted[0].relations[0].key == "👍"


async def test_real_storage_lane_binds_edits_and_reactions_by_scope(tmp_path):
    # The Q1 lane: one edit event and one reaction event are admitted
    # through the real pipeline into SQLiteStorage, the bot's outbound
    # Telegram copy of the target message is stored, and the runner's own
    # enrichment binds each relation per destination scope. The bare-chat
    # route binds — the bound_owned mutation proof for the edit, a bound
    # referential fact for the reaction — while topic-scoped destinations
    # (sibling topics, and a route naming a thread the bare record never
    # carried) refuse with out_of_scope and suppress the mutation. Core
    # carries no thread_scoped discriminator at this pin, so the full Q1
    # outcome stays the cross-repo follow-up; this pins that real storage
    # never crosses a topic boundary today.
    from medre.core.engine.pipeline import PipelineConfig, PipelineRunner
    from medre.core.events import (
        CanonicalEvent,
        EventKind,
        EventMetadata,
        EventRelation,
    )
    from medre.core.events.bus import EventBus
    from medre.core.events.canonical import NativeMessageRef
    from medre.core.planning import FallbackResolver, RelationResolver
    from medre.core.planning.relation_binding import (
        mutation_binding_suppression_error,
    )
    from medre.core.routing import Router
    from medre.core.storage.sqlite.storage import SQLiteStorage

    now = datetime.now(UTC)
    target = CanonicalEvent(
        event_id="matrix-target",
        event_kind=EventKind.MESSAGE_CREATED,
        schema_version=1,
        timestamp=now,
        source_adapter="matrix_bridge",
        source_transport_id="@river:example.org",
        source_channel_id="!room:example.org",
        parent_event_id=None,
        lineage=(),
        relations=(),
        payload={"text": "Original body"},
        metadata=EventMetadata(),
        source_native_ref=NativeRef("matrix_bridge", "!room:example.org", "$target"),
    )

    def aimed(event_id, kind, relation_type, payload, key=None, fallback=None):
        relation = EventRelation(
            relation_type=relation_type,
            target_event_id="matrix-target",
            target_native_ref=NativeRef("telegram_bridge", PLAIN, "31"),
            key=key,
            fallback_text=fallback,
            metadata={},
        )
        return CanonicalEvent(
            event_id=event_id,
            event_kind=kind,
            schema_version=1,
            timestamp=now,
            source_adapter="matrix_bridge",
            source_transport_id="@river:example.org",
            source_channel_id="!room:example.org",
            parent_event_id=None,
            lineage=(),
            relations=(relation,),
            payload=payload,
            metadata=EventMetadata(),
            source_native_ref=NativeRef("matrix_bridge", "!room:example.org", event_id),
        )

    edit = aimed(
        "matrix-edit",
        EventKind.MESSAGE_EDITED,
        "edit",
        {"text": "Corrected body"},
        fallback="Corrected body",
    )
    reaction = aimed(
        "matrix-reaction",
        EventKind.MESSAGE_REACTED,
        "reaction",
        {"key": "👍"},
        key="👍",
    )

    storage = SQLiteStorage(str(tmp_path / "lane.sqlite3"))
    await storage.initialize()
    try:
        runner = PipelineRunner(
            PipelineConfig(
                storage=storage,
                router=Router([]),
                fallback_resolver=FallbackResolver(),
                relation_resolver=RelationResolver(storage=storage),
                adapters={},
                event_bus=EventBus(),
            )
        )
        for event in (target, edit, reaction):
            admitted = await runner.admit_ingress(event, "live")
            assert admitted.created and admitted.work_status == "pending"
        # The bot's delivered copy is the outbound record binding resolves:
        # the bare chat in native_channel_id, no topic.
        await storage.store_native_ref(
            NativeMessageRef(
                id="nref-lane-outbound",
                event_id="matrix-target",
                adapter="telegram_bridge",
                native_channel_id=PLAIN,
                native_message_id="31",
                native_thread_id=None,
                native_relation_id=None,
                direction="outbound",
                metadata={},
                created_at=now,
            )
        )

        bound_edit = await runner._enrich_relations_for_target(
            edit, "telegram_bridge", PLAIN
        )
        fact = bound_edit.relations[0].target_fact
        assert fact is not None
        assert fact.status == "bound_owned"
        assert fact.native_channel_id == PLAIN
        assert fact.native_message_id == "31"
        assert fact.native_thread_id is None
        assert fact.direction == "outbound"
        assert mutation_binding_suppression_error(bound_edit) is None
        bound_reaction = await runner._enrich_relations_for_target(
            reaction, "telegram_bridge", PLAIN
        )
        referential = bound_reaction.relations[0].target_fact
        assert referential is not None and referential.status == "bound"
        assert referential.native_message_id == "31"

        # Sibling topics and the thread-naming route the bare record never
        # carried all refuse: no chat-scoped record matches a topic channel.
        for channel in (f"{PLAIN}/{TOPIC}", f"{PLAIN}/{TOPIC + 1}"):
            topic_edit = await runner._enrich_relations_for_target(
                edit, "telegram_bridge", channel
            )
            assert topic_edit.relations[0].target_fact.status == "out_of_scope"
            assert mutation_binding_suppression_error(topic_edit) is not None
            topic_reaction = await runner._enrich_relations_for_target(
                reaction, "telegram_bridge", channel
            )
            assert topic_reaction.relations[0].target_fact.status == "out_of_scope"
    finally:
        await storage.close()


async def test_poll_receipts_confirm_only_admitted_prefix_and_reset_idle_offset(bot):
    # One frozen instant anchors the whole test: the context clock and the
    # wire timestamps derive from it, so a wall-second boundary between
    # fixture construction and startup cannot reclassify a live message
    # as recovered (the stale guard floors the start time to the wire's
    # second granularity and drops strictly-earlier events).
    started = datetime.now(UTC)
    wire_second = int(started.timestamp())
    admitted = []
    blocked = asyncio.Event()
    batches = iter(
        [
            [
                update(9, edited_at=wire_second),
                update(7, sender=99, edited_at=wire_second),
                update(8, edited_at=wire_second),
            ],
            [
                update(8, edited_at=wire_second),
                update(9, edited_at=wire_second),
                update(10, topic=43, edited_at=wire_second),
                update(11, bot=True, edited_at=wire_second),
            ],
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
    await adapter.start(context(admit_inbound=admit, clock=lambda: started))
    try:
        assert bot.get_updates.await_count == 1
        assert (await adapter.health_check()).health == "healthy"
        assert adapter.startup_info()["bot_id"] == "99"
        async with asyncio.timeout(4):
            await blocked.wait()
        assert admitted == ["8", "8", "9"]
        requests = bot.get_updates.await_args_list
        assert [call.kwargs["offset"] for call in requests] == [None, 8, 12, None]
        assert all(
            call.kwargs["allowed_updates"]
            == ["message", "edited_message", "message_reaction"]
            for call in requests
        )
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


async def test_bot_api_over_http_preserves_poll_offset_and_topic(monkeypatch):
    import json

    from aiogram import Bot
    from aiogram.client.session.aiohttp import AiohttpSession
    from aiogram.client.telegram import TelegramAPIServer
    from aiohttp import web

    from medre.adapters.telegram import session

    poll_requests = []
    send_requests = []
    admitted = []
    acknowledgment = asyncio.Event()
    close_poll = asyncio.Event()

    async def endpoint(request):
        method = request.match_info["method"].lower()
        data = await request.post()
        if method == "getme":
            result = {
                "id": 99,
                "is_bot": True,
                "first_name": "Fixture",
                "can_join_groups": True,
                "can_read_all_group_messages": True,
                "supports_guest_queries": False,
                "supports_inline_queries": False,
                "needs_inline_query_location": False,
                "can_connect_to_business": False,
                "has_main_web_app": False,
                "has_topics_enabled": False,
                "allows_users_to_create_topics": False,
                "has_topic_sidebar": False,
                "can_manage_bots": False,
                "supports_join_request_queries": False,
            }
        elif method == "getwebhookinfo":
            result = {
                "url": "",
                "has_custom_certificate": False,
                "pending_update_count": 2,
            }
        elif method == "getupdates":
            poll_requests.append(dict(data))
            offset = data.get("offset")
            if offset is None:
                result = [
                    update(21).model_dump(
                        mode="json", by_alias=True, exclude_none=True
                    ),
                    update(22).model_dump(
                        mode="json", by_alias=True, exclude_none=True
                    ),
                ]
            elif offset == "22":
                result = [
                    update(22).model_dump(
                        mode="json", by_alias=True, exclude_none=True
                    ),
                ]
            else:
                acknowledgment.set()
                await close_poll.wait()
                result = []
        elif method == "sendmessage":
            send_requests.append(dict(data))
            if len(send_requests) == 2:
                return web.json_response(
                    {
                        "ok": False,
                        "error_code": 429,
                        "description": "Flood control",
                        "parameters": {"retry_after": 2},
                    },
                    status=429,
                )
            result = update(77).message.model_dump(
                mode="json", by_alias=True, exclude_none=True
            )
        else:
            raise web.HTTPNotFound()
        return web.json_response({"ok": True, "result": result})

    async def admit(event, provenance, *, attachment=None):
        msg_id = event.source_native_ref.native_message_id
        admitted.append(msg_id)
        if admitted == ["21", "22"]:
            raise RuntimeError("Durable admission temporarily unavailable")
        return AdmissionResult(event.event_id, True, provenance, "pending")

    server = web.Application()
    server.router.add_post("/bot{token}/{method}", endpoint)
    runner = web.AppRunner(server, shutdown_timeout=1)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        port = runner.addresses[0][1]
        api = TelegramAPIServer.from_base(f"http://127.0.0.1:{port}")

        def loopback_bot(token):
            return Bot(token, session=AiohttpSession(api=api))

        monkeypatch.setattr(session, "Bot", loopback_bot)
        token = "99:loopback-fixture"
        adapter = TelegramAdapter(TelegramConfig("telegram_bridge", (ADDRESS,), token))
        await adapter.start(context(admit_inbound=admit))
        try:
            async with asyncio.timeout(6):
                await acknowledgment.wait()
            assert admitted == ["21", "22", "22"]
            assert [poll.get("offset") for poll in poll_requests] == [None, "22", "23"]
            assert all(
                json.loads(poll["allowed_updates"])
                == ["message", "edited_message", "message_reaction"]
                for poll in poll_requests
            )

            result = RenderingResult(
                "source", "telegram_bridge", ADDRESS, {"text": "Fixture"}
            )
            handoff = await adapter.deliver(result)
            assert handoff.native_message_id == "77"
            assert send_requests[0]["chat_id"] == str(CHAT)
            assert send_requests[0]["message_thread_id"] == str(TOPIC)
            assert json.loads(send_requests[0]["link_preview_options"]) == {
                "is_disabled": True
            }
            with pytest.raises(AdapterSendError) as limited:
                await adapter.deliver(result)
            assert limited.value.retry_after_seconds == 2
        finally:
            close_poll.set()
            await adapter.stop()
    finally:
        await runner.cleanup()


async def test_send_deadline_covers_the_full_sdk_call(bot, monkeypatch):
    from medre.adapters.telegram import session

    monkeypatch.setattr(session, "SEND_TIMEOUT", 0.01)

    async def poll(*, timeout, **kwargs):
        if timeout == 1:
            return []
        await asyncio.Event().wait()

    bot.get_updates.side_effect = poll

    async def blocked_send(*args, **kwargs):
        await asyncio.Event().wait()

    bot.send_message.side_effect = blocked_send
    adapter = TelegramAdapter(TelegramConfig("telegram_bridge", (ADDRESS,), "fixture"))
    await adapter.start(context(admit_inbound=AsyncMock()))
    try:
        result = RenderingResult(
            "source", "telegram_bridge", ADDRESS, {"text": "Fixture"}
        )
        with pytest.raises(AdapterPermanentError, match="acceptance is unknown"):
            await adapter.deliver(result)
        bot.send_message.assert_awaited_once()
    finally:
        await adapter.stop()


async def test_cancelled_native_send_checkpoints_uncertainty(bot):
    from medre.core.contracts.delivery import DeferredHandoffFailed
    from medre.core.events.delivery import DeliveryAttemptProvenance

    async def poll(**kwargs):
        if kwargs.get("timeout") == 1:
            return []
        await asyncio.Event().wait()

    bot.get_updates.side_effect = poll
    sink = AsyncMock(return_value="committed")
    ctx = context(admit_inbound=AsyncMock(), report_delivery_feedback=sink)
    adapter = TelegramAdapter(TelegramConfig("telegram_bridge", (ADDRESS,), "secret"))
    await adapter.start(ctx)
    entered = asyncio.Event()

    async def stalled(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    bot.send_message.side_effect = stalled
    provenance = DeliveryAttemptProvenance(
        "source", "plan", "telegram_bridge", ADDRESS, "outbox", 1, "live"
    )
    result = RenderingResult(
        "source",
        "telegram_bridge",
        ADDRESS,
        {"text": "hello"},
        attempt_provenance=provenance,
    )
    sending = asyncio.create_task(adapter.deliver(result))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        sending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sending
        sink.assert_awaited_once()
        feedback = sink.await_args.args[0]
        assert isinstance(feedback, DeferredHandoffFailed)
        assert feedback.attempt_provenance == provenance
        assert feedback.outcome == "permanent_failed"
    finally:
        sending.cancel()
        await asyncio.gather(sending, return_exceptions=True)
        await adapter.stop()


# ---------------------------------------------------------------------------
# Native reply payload contract and send path
# ---------------------------------------------------------------------------


def reply_result(payload):
    return RenderingResult("source", "telegram_bridge", ADDRESS, payload)


def start_reply_adapter(bot):
    async def poll(*, timeout, **_):
        if timeout == 1:
            return []
        await asyncio.Event().wait()

    bot.get_updates.side_effect = poll
    return TelegramAdapter(TelegramConfig("telegram_bridge", (ADDRESS,), "fixture"))


async def test_deliver_rejects_foreign_payload_keys(bot):
    bot.send_message.return_value = update(101).message
    adapter = start_reply_adapter(bot)
    await adapter.start(context(admit_inbound=AsyncMock()))
    try:
        with pytest.raises(AdapterPermanentError, match="unexpected"):
            await adapter.deliver(
                reply_result({"text": "hi", "attachments": [], "text2": "x"})
            )
        bot.send_message.assert_not_called()
    finally:
        await adapter.stop()


async def test_deliver_rejects_malformed_reply_payloads(bot):
    adapter = start_reply_adapter(bot)
    await adapter.start(context(admit_inbound=AsyncMock()))
    try:
        for payload in (
            {"text": "hi", "reply_native_ref": "55"},
            {"text": "hi", "reply_fallback_text": "Earlier topic"},
            {
                "text": "hi",
                "reply_native_ref": "not-a-message-id",
                "reply_fallback_text": "Earlier topic",
            },
            {
                "text": "hi",
                "reply_native_ref": "009",
                "reply_fallback_text": "Earlier topic",
            },
            {
                "text": "hi",
                "reply_native_ref": "0",
                "reply_fallback_text": "Earlier topic",
            },
            {
                "text": "hi",
                "reply_native_ref": "9" * 5000,
                "reply_fallback_text": "Earlier topic",
            },
            {
                "text": "hi",
                "reply_native_ref": "55",
                "reply_fallback_text": "x" * 5000,
            },
            {"text": "hi", "reply_native_ref": 55, "reply_fallback_text": "Earlier"},
            {"text": "hi", "reply_native_ref": "55", "reply_fallback_text": 7},
        ):
            with pytest.raises(AdapterPermanentError, match="reply"):
                await adapter.deliver(reply_result(payload))
        bot.send_message.assert_not_called()
    finally:
        await adapter.stop()


async def test_send_passes_reply_parameters_with_explicit_scope(bot):
    bot.send_message.return_value = update(102).message
    adapter = start_reply_adapter(bot)
    await adapter.start(context(admit_inbound=AsyncMock()))
    try:
        from aiogram.types import ReplyParameters

        handoff = await adapter.deliver(
            reply_result(
                {
                    "text": "Fixture",
                    "reply_native_ref": "77",
                    "reply_fallback_text": "Earlier topic",
                }
            )
        )
        assert handoff.native_message_id == "102"
        call = bot.send_message.await_args
        assert call.args == (CHAT, "Fixture")
        assert call.kwargs["message_thread_id"] == TOPIC
        reply = call.kwargs["reply_parameters"]
        assert isinstance(reply, ReplyParameters)
        assert reply.message_id == 77
        assert reply.chat_id == CHAT
        await adapter.deliver(reply_result({"text": "Plain"}))
        assert bot.send_message.await_args_list[-1].kwargs["reply_parameters"] is None
    finally:
        await adapter.stop()


async def test_deleted_reply_target_degrades_inline_and_stays_terminal(bot):
    from aiogram.exceptions import TelegramBadRequest

    bot.send_message.side_effect = [
        TelegramBadRequest(method=None, message="message to be replied not found"),
        update(103).message,
    ]
    adapter = start_reply_adapter(bot)
    await adapter.start(context(admit_inbound=AsyncMock()))
    try:
        handoff = await adapter.deliver(
            reply_result(
                {
                    "text": "Fixture",
                    "reply_native_ref": "77",
                    "reply_fallback_text": "Earlier topic",
                }
            )
        )
        assert handoff.native_message_id == "103"
        assert handoff.metadata == {"telegram": {"reply_degraded": True}}
        assert bot.send_message.await_count == 2
        retry = bot.send_message.await_args_list[-1]
        assert retry.args == (CHAT, "[replying to: Earlier topic] Fixture")
        assert retry.kwargs["reply_parameters"] is None
        assert retry.kwargs["message_thread_id"] == TOPIC

        bot.send_message.side_effect = TelegramBadRequest(
            method=None, message="chat not found"
        )
        bot.send_message.reset_mock()
        with pytest.raises(AdapterPermanentError, match="rejected the message"):
            await adapter.deliver(
                reply_result(
                    {
                        "text": "Fixture",
                        "reply_native_ref": "77",
                        "reply_fallback_text": "Earlier topic",
                    }
                )
            )
        assert bot.send_message.await_count == 1
    finally:
        await adapter.stop()


async def test_empty_budgeted_quote_still_keeps_the_degraded_marker(bot):
    # A body that consumes the character budget down to the reserved
    # wrapper renders reply_fallback_text="", and the adapter passes the
    # empty string through: the missing-target re-send must still compose
    # the [replying to: ] marker around it and mark the degradation.
    from aiogram.exceptions import TelegramBadRequest

    bot.send_message.side_effect = [
        TelegramBadRequest(method=None, message="message to be replied not found"),
        update(104).message,
    ]
    adapter = start_reply_adapter(bot)
    await adapter.start(context(admit_inbound=AsyncMock()))
    try:
        handoff = await adapter.deliver(
            reply_result(
                {
                    "text": "Fixture",
                    "reply_native_ref": "77",
                    "reply_fallback_text": "",
                }
            )
        )
        assert handoff.native_message_id == "104"
        assert handoff.metadata == {"telegram": {"reply_degraded": True}}
        assert bot.send_message.await_count == 2
        retry = bot.send_message.await_args_list[-1]
        assert retry.args == (CHAT, "[replying to: ] Fixture")
        assert retry.kwargs["reply_parameters"] is None
        assert retry.kwargs["message_thread_id"] == TOPIC
    finally:
        await adapter.stop()


async def test_deleted_plain_supergroup_target_refuses_then_degrades_inline(
    monkeypatch,
):
    import json

    from aiogram import Bot
    from aiogram.client.session.aiohttp import AiohttpSession
    from aiogram.client.telegram import TelegramAPIServer
    from aiohttp import web

    from medre.adapters.telegram import session

    send_requests = []
    deliveries = []
    message_ids = iter((77, 88))
    deleted_targets: set[str] = set()
    close_poll = asyncio.Event()

    async def endpoint(request):
        method = request.match_info["method"].lower()
        data = await request.post()
        if method == "getme":
            result = {
                "id": 99,
                "is_bot": True,
                "first_name": "Fixture",
                "can_join_groups": True,
                "can_read_all_group_messages": True,
                "supports_guest_queries": False,
                "supports_inline_queries": False,
                "needs_inline_query_location": False,
                "can_connect_to_business": False,
                "has_main_web_app": False,
                "has_topics_enabled": False,
                "allows_users_to_create_topics": False,
                "has_topic_sidebar": False,
                "can_manage_bots": False,
                "supports_join_request_queries": False,
            }
        elif method == "getwebhookinfo":
            result = {
                "url": "",
                "has_custom_certificate": False,
                "pending_update_count": 0,
            }
        elif method == "getupdates":
            if data.get("offset") is None:
                result = []
            else:
                await close_poll.wait()
                result = []
        elif method == "sendmessage":
            send_requests.append(dict(data))
            reply = (
                json.loads(data["reply_parameters"])
                if data.get("reply_parameters")
                else None
            )
            if reply is not None and str(reply["message_id"]) in deleted_targets:
                # Deleted targets deliver only when the ordinary-chat flag
                # authorizes the standalone post.
                if not (
                    data.get("message_thread_id") is None
                    and reply.get("allow_sending_without_reply") is True
                ):
                    return web.json_response(
                        {
                            "ok": False,
                            "error_code": 400,
                            "description": "Bad Request: message to be replied not found",
                        },
                        status=400,
                    )
            message_id = next(message_ids)
            deliveries.append(message_id)
            result = update(message_id, topic=None).message.model_dump(
                mode="json", by_alias=True, exclude_none=True
            )
        else:
            raise web.HTTPNotFound()
        return web.json_response({"ok": True, "result": result})

    server = web.Application()
    server.router.add_post("/bot{token}/{method}", endpoint)
    runner = web.AppRunner(server, shutdown_timeout=1)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        port = runner.addresses[0][1]
        api = TelegramAPIServer.from_base(f"http://127.0.0.1:{port}")
        monkeypatch.setattr(
            session, "Bot", lambda token: Bot(token, session=AiohttpSession(api=api))
        )
        adapter = TelegramAdapter(
            TelegramConfig("telegram_bridge", (PLAIN,), "99:loopback-fixture")
        )
        await adapter.start(context(admit_inbound=AsyncMock()))
        try:
            seeded = await adapter.deliver(
                RenderingResult("source", "telegram_bridge", PLAIN, {"text": "Seeded"})
            )
            assert seeded.native_message_id == "77"
            deleted_targets.add("77")
            handoff = await adapter.deliver(
                RenderingResult(
                    "source",
                    "telegram_bridge",
                    PLAIN,
                    {
                        "text": "Fixture",
                        "reply_native_ref": "77",
                        "reply_fallback_text": "Deleted topic",
                    },
                )
            )
            assert handoff.native_message_id == "88"
            # The plain scope refuses a deleted target exactly as a topic
            # does: one refused reply, one standalone re-send carrying the
            # inline fallback, and the handoff records the degradation.
            assert len(send_requests) == 3
            assert json.loads(send_requests[1]["reply_parameters"]) == {
                "chat_id": CHAT,
                "message_id": 77,
                "allow_sending_without_reply": False,
            }
            assert "message_thread_id" not in send_requests[1]
            assert send_requests[2]["text"] == "[replying to: Deleted topic] Fixture"
            assert "reply_parameters" not in send_requests[2]
            assert handoff.metadata == {"telegram": {"reply_degraded": True}}
            assert deliveries == [77, 88]
        finally:
            close_poll.set()
            await adapter.stop()
    finally:
        await runner.cleanup()


async def test_deleted_forum_topic_target_refuses_then_degrades_inline(monkeypatch):
    import json

    from aiogram import Bot
    from aiogram.client.session.aiohttp import AiohttpSession
    from aiogram.client.telegram import TelegramAPIServer
    from aiohttp import web

    from medre.adapters.telegram import session

    send_requests = []
    deliveries = []
    message_ids = iter((77, 88))
    deleted_targets: set[str] = set()
    close_poll = asyncio.Event()

    async def endpoint(request):
        method = request.match_info["method"].lower()
        data = await request.post()
        if method == "getme":
            result = {
                "id": 99,
                "is_bot": True,
                "first_name": "Fixture",
                "can_join_groups": True,
                "can_read_all_group_messages": True,
                "supports_guest_queries": False,
                "supports_inline_queries": False,
                "needs_inline_query_location": False,
                "can_connect_to_business": False,
                "has_main_web_app": False,
                "has_topics_enabled": False,
                "allows_users_to_create_topics": False,
                "has_topic_sidebar": False,
                "can_manage_bots": False,
                "supports_join_request_queries": False,
            }
        elif method == "getwebhookinfo":
            result = {
                "url": "",
                "has_custom_certificate": False,
                "pending_update_count": 0,
            }
        elif method == "getupdates":
            if data.get("offset") is None:
                result = []
            else:
                await close_poll.wait()
                result = []
        elif method == "sendmessage":
            send_requests.append(dict(data))
            reply = (
                json.loads(data["reply_parameters"])
                if data.get("reply_parameters")
                else None
            )
            # The forum-topic API treats allow_sending_without_reply as
            # always false: a deleted target refuses any reply attempt.
            if reply is not None and str(reply["message_id"]) in deleted_targets:
                return web.json_response(
                    {
                        "ok": False,
                        "error_code": 400,
                        "description": "Bad Request: message to be replied not found",
                    },
                    status=400,
                )
            message_id = next(message_ids)
            deliveries.append(message_id)
            result = update(message_id).message.model_dump(
                mode="json", by_alias=True, exclude_none=True
            )
        else:
            raise web.HTTPNotFound()
        return web.json_response({"ok": True, "result": result})

    server = web.Application()
    server.router.add_post("/bot{token}/{method}", endpoint)
    runner = web.AppRunner(server, shutdown_timeout=1)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        port = runner.addresses[0][1]
        api = TelegramAPIServer.from_base(f"http://127.0.0.1:{port}")
        monkeypatch.setattr(
            session, "Bot", lambda token: Bot(token, session=AiohttpSession(api=api))
        )
        adapter = TelegramAdapter(
            TelegramConfig("telegram_bridge", (ADDRESS,), "99:loopback-fixture")
        )
        await adapter.start(context(admit_inbound=AsyncMock()))
        try:
            seeded = await adapter.deliver(
                RenderingResult(
                    "source", "telegram_bridge", ADDRESS, {"text": "Seeded"}
                )
            )
            assert seeded.native_message_id == "77"
            deleted_targets.add("77")
            handoff = await adapter.deliver(
                reply_result(
                    {
                        "text": "Fixture",
                        "reply_native_ref": "77",
                        "reply_fallback_text": "Deleted topic",
                    }
                )
            )
            assert handoff.native_message_id == "88"
            # Refusal once on the flagged reply, standalone re-send once:
            # exactly one message delivers, and the handoff records the
            # degradation.
            assert len(send_requests) == 3
            assert json.loads(send_requests[1]["reply_parameters"]) == {
                "chat_id": CHAT,
                "message_id": 77,
            }
            assert send_requests[2]["text"] == "[replying to: Deleted topic] Fixture"
            assert "reply_parameters" not in send_requests[2]
            assert send_requests[2]["message_thread_id"] == str(TOPIC)
            assert handoff.metadata == {"telegram": {"reply_degraded": True}}
            assert deliveries == [77, 88]
        finally:
            close_poll.set()
            await adapter.stop()
    finally:
        await runner.cleanup()


async def test_bot_api_wire_carries_reply_parameters(monkeypatch):
    import json

    from aiogram import Bot
    from aiogram.client.session.aiohttp import AiohttpSession
    from aiogram.client.telegram import TelegramAPIServer
    from aiohttp import web

    from medre.adapters.telegram import session

    send_requests = []
    close_poll = asyncio.Event()

    async def endpoint(request):
        method = request.match_info["method"].lower()
        data = await request.post()
        if method == "getme":
            result = {
                "id": 99,
                "is_bot": True,
                "first_name": "Fixture",
                "can_join_groups": True,
                "can_read_all_group_messages": True,
                "supports_guest_queries": False,
                "supports_inline_queries": False,
                "needs_inline_query_location": False,
                "can_connect_to_business": False,
                "has_main_web_app": False,
                "has_topics_enabled": False,
                "allows_users_to_create_topics": False,
                "has_topic_sidebar": False,
                "can_manage_bots": False,
                "supports_join_request_queries": False,
            }
        elif method == "getwebhookinfo":
            result = {
                "url": "",
                "has_custom_certificate": False,
                "pending_update_count": 0,
            }
        elif method == "getupdates":
            if data.get("offset") is None:
                result = []
            else:
                await close_poll.wait()
                result = []
        elif method == "sendmessage":
            send_requests.append(dict(data))
            result = update(88).message.model_dump(
                mode="json", by_alias=True, exclude_none=True
            )
        else:
            raise web.HTTPNotFound()
        return web.json_response({"ok": True, "result": result})

    server = web.Application()
    server.router.add_post("/bot{token}/{method}", endpoint)
    runner = web.AppRunner(server, shutdown_timeout=1)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        port = runner.addresses[0][1]
        api = TelegramAPIServer.from_base(f"http://127.0.0.1:{port}")
        monkeypatch.setattr(
            session,
            "Bot",
            lambda token: Bot(token, session=AiohttpSession(api=api)),
        )
        adapter = TelegramAdapter(
            TelegramConfig("telegram_bridge", (ADDRESS,), "99:loopback-fixture")
        )
        await adapter.start(context(admit_inbound=AsyncMock()))
        try:
            handoff = await adapter.deliver(
                reply_result(
                    {
                        "text": "Fixture",
                        "reply_native_ref": "77",
                        "reply_fallback_text": "Earlier topic",
                    }
                )
            )
            assert handoff.native_message_id == "88"
            assert json.loads(send_requests[0]["reply_parameters"]) == {
                "chat_id": CHAT,
                "message_id": 77,
            }
            assert send_requests[0]["message_thread_id"] == str(TOPIC)
        finally:
            close_poll.set()
            await adapter.stop()
    finally:
        await runner.cleanup()


# ---------------------------------------------------------------------------
# Native reaction payload contract and send path
# ---------------------------------------------------------------------------


def reaction_result(payload):
    return RenderingResult("source", "telegram_bridge", ADDRESS, payload)


async def test_deliver_rejects_malformed_reaction_payloads(bot):
    adapter = start_reply_adapter(bot)
    await adapter.start(context(admit_inbound=AsyncMock()))
    try:
        for payload in (
            {"reaction_native_ref": "77"},
            {"reaction_emoji": "👍"},
            {"text": "hi", "reaction_native_ref": "77", "reaction_emoji": "👍"},
            {"reaction_native_ref": "not-a-message-id", "reaction_emoji": "👍"},
            {"reaction_native_ref": "077", "reaction_emoji": "👍"},
            {"reaction_native_ref": "0", "reaction_emoji": "👍"},
            {"reaction_native_ref": 77, "reaction_emoji": "👍"},
            {"reaction_native_ref": "77", "reaction_emoji": 77},
            {"reaction_native_ref": "77", "reaction_emoji": ""},
            {"reaction_native_ref": "77", "reaction_emoji": "👍\x07"},
        ):
            with pytest.raises(AdapterPermanentError, match="reaction"):
                await adapter.deliver(reaction_result(payload))
        with pytest.raises(AdapterPermanentError, match="unexpected"):
            await adapter.deliver(
                reaction_result({"text": "hi", "bogus": True, "reaction_emoji": "👍"})
            )
        bot.send_message.assert_not_called()
        bot.set_message_reaction.assert_not_called()
    finally:
        await adapter.stop()


async def test_deliver_sets_the_bound_reaction(bot):
    from aiogram.types import ReactionTypeEmoji

    adapter = start_reply_adapter(bot)
    await adapter.start(context(admit_inbound=AsyncMock()))
    try:
        handoff = await adapter.deliver(
            reaction_result({"reaction_native_ref": "77", "reaction_emoji": "👍"})
        )
        call = bot.set_message_reaction.await_args
        assert call.args == (CHAT, 77)
        assert call.kwargs["reaction"] == [ReactionTypeEmoji(emoji="👍")]
        assert handoff.native_message_id is None
        assert handoff.native_channel_id == str(CHAT)
        assert handoff.native_thread_id is None
        assert handoff.confirmation_level == "remote_service"
        assert handoff.metadata == {"telegram": {"reaction_applied": True}}
    finally:
        await adapter.stop()


async def test_reaction_refusal_is_terminal_without_text_noise(bot):
    from aiogram.exceptions import TelegramBadRequest

    bot.set_message_reaction.side_effect = TelegramBadRequest(
        method=None, message="Bad Request: REACTION_EMOJI_INVALID"
    )
    adapter = start_reply_adapter(bot)
    await adapter.start(context(admit_inbound=AsyncMock()))
    try:
        with pytest.raises(AdapterPermanentError, match="rejected the reaction"):
            await adapter.deliver(
                reaction_result({"reaction_native_ref": "77", "reaction_emoji": "🙅"})
            )
        bot.send_message.assert_not_called()
    finally:
        await adapter.stop()


async def test_reaction_crosses_the_bot_api_wire(monkeypatch):
    import json

    from aiogram import Bot
    from aiogram.client.session.aiohttp import AiohttpSession
    from aiogram.client.telegram import TelegramAPIServer
    from aiohttp import web

    from medre.adapters.telegram import session

    reaction_requests = []
    close_poll = asyncio.Event()

    async def endpoint(request):
        method = request.match_info["method"].lower()
        data = await request.post()
        if method == "getme":
            result = {
                "id": 99,
                "is_bot": True,
                "first_name": "Fixture",
                "can_join_groups": True,
                "can_read_all_group_messages": True,
                "supports_guest_queries": False,
                "supports_inline_queries": False,
                "needs_inline_query_location": False,
                "can_connect_to_business": False,
                "has_main_web_app": False,
                "has_topics_enabled": False,
                "allows_users_to_create_topics": False,
                "has_topic_sidebar": False,
                "can_manage_bots": False,
                "supports_join_request_queries": False,
            }
        elif method == "getwebhookinfo":
            result = {
                "url": "",
                "has_custom_certificate": False,
                "pending_update_count": 0,
            }
        elif method == "getupdates":
            if data.get("offset") is None:
                result = []
            else:
                await close_poll.wait()
                result = []
        elif method == "setmessagereaction":
            reaction_requests.append(dict(data))
            result = True
        else:
            raise web.HTTPNotFound()
        return web.json_response({"ok": True, "result": result})

    server = web.Application()
    server.router.add_post("/bot{token}/{method}", endpoint)
    runner = web.AppRunner(server, shutdown_timeout=1)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        port = runner.addresses[0][1]
        api = TelegramAPIServer.from_base(f"http://127.0.0.1:{port}")
        monkeypatch.setattr(
            session, "Bot", lambda token: Bot(token, session=AiohttpSession(api=api))
        )
        adapter = TelegramAdapter(
            TelegramConfig("telegram_bridge", (ADDRESS,), "99:loopback-fixture")
        )
        await adapter.start(context(admit_inbound=AsyncMock()))
        try:
            await adapter.deliver(
                reaction_result({"reaction_native_ref": "77", "reaction_emoji": "👍"})
            )
            assert reaction_requests[0]["chat_id"] == str(CHAT)
            assert reaction_requests[0]["message_id"] == "77"
            assert json.loads(reaction_requests[0]["reaction"]) == [
                {"type": "emoji", "emoji": "👍"}
            ]
        finally:
            close_poll.set()
            await adapter.stop()
    finally:
        await runner.cleanup()


# ---------------------------------------------------------------------------
# Transient typing port
# ---------------------------------------------------------------------------


def start_typing_adapter(bot):
    async def poll(*, timeout, **_):
        if timeout == 1:
            return []
        await asyncio.Event().wait()

    bot.get_updates.side_effect = poll
    return TelegramAdapter(
        TelegramConfig("telegram_bridge", (ADDRESS, PLAIN), "fixture")
    )


async def test_send_typing_ports_the_target_to_a_chat_action(bot):
    adapter = start_typing_adapter(bot)
    await adapter.start(context(admit_inbound=AsyncMock()))
    try:
        await adapter.send_typing(
            TypingUpdate(TypingTarget("telegram_bridge", ADDRESS), 30.0)
        )
        call = bot.send_chat_action.await_args
        assert call.args == (CHAT, "typing")
        assert call.kwargs["message_thread_id"] == TOPIC
        await adapter.send_typing(
            TypingUpdate(TypingTarget("telegram_bridge", PLAIN), 30.0)
        )
        assert (
            bot.send_chat_action.await_args_list[-1].kwargs["message_thread_id"] is None
        )
        # A zero timeout is a clear; Telegram has no explicit stop for the
        # indicator, so the adapter makes no network call at all.
        await adapter.send_typing(
            TypingUpdate(TypingTarget("telegram_bridge", ADDRESS), 0.0)
        )
        assert bot.send_chat_action.await_count == 2
        # A lease shorter than the indicator's own lifetime makes no call
        # either: the indicator cannot be stopped, so a lease that cannot
        # cover its lifetime must not start one at all.
        await adapter.send_typing(
            TypingUpdate(TypingTarget("telegram_bridge", ADDRESS), 1.0)
        )
        assert bot.send_chat_action.await_count == 2
    finally:
        await adapter.stop()


async def test_send_typing_refuses_mismatched_or_unavailable_sessions(bot):
    adapter = TelegramAdapter(
        TelegramConfig("telegram_bridge", (ADDRESS,), "example-secret")
    )
    with pytest.raises(AdapterSendError, match="unavailable"):
        await adapter.send_typing(
            TypingUpdate(TypingTarget("telegram_bridge", ADDRESS), 30.0)
        )
    await adapter.start(context(admit_inbound=AsyncMock()))
    try:
        with pytest.raises(AdapterSendError, match="unavailable"):
            await adapter.send_typing(
                TypingUpdate(TypingTarget("other-bridge", ADDRESS), 30.0)
            )
        with pytest.raises(AdapterPermanentError, match="allowed chat or topic"):
            await adapter.send_typing(
                TypingUpdate(TypingTarget("telegram_bridge", str(CHAT + 1)), 30.0)
            )
        bot.send_chat_action.assert_not_called()
    finally:
        await adapter.stop()


async def test_send_typing_maps_sdk_failures_without_leaking_secrets(bot):
    from aiogram.exceptions import (
        TelegramBadRequest,
        TelegramForbiddenError,
        TelegramRetryAfter,
    )
    from aiogram.methods import SendChatAction

    adapter = start_typing_adapter(bot)
    await adapter.start(context(admit_inbound=AsyncMock()))
    try:
        bot.send_chat_action.side_effect = TelegramRetryAfter(
            SendChatAction(chat_id=CHAT, action="typing"), "example-secret", 7
        )
        with pytest.raises(AdapterSendError) as limited:
            await adapter.send_typing(
                TypingUpdate(TypingTarget("telegram_bridge", ADDRESS), 30.0)
            )
        assert limited.value.retry_after_seconds == 7
        assert "example-secret" not in str(limited.value)

        bot.send_chat_action.side_effect = TelegramForbiddenError(
            SendChatAction(chat_id=CHAT, action="typing"), "example-secret"
        )
        with pytest.raises(
            AdapterPermanentError, match="typing indicator"
        ) as forbidden:
            await adapter.send_typing(
                TypingUpdate(TypingTarget("telegram_bridge", ADDRESS), 30.0)
            )
        assert "example-secret" not in str(forbidden.value)
        bot.send_chat_action.side_effect = TelegramBadRequest(
            SendChatAction(chat_id=CHAT, action="typing"), "chat not found"
        )
        with pytest.raises(AdapterPermanentError, match="typing indicator"):
            await adapter.send_typing(
                TypingUpdate(TypingTarget("telegram_bridge", ADDRESS), 30.0)
            )
    finally:
        await adapter.stop()


async def test_typing_action_crosses_the_bot_api_wire(monkeypatch):
    from aiogram import Bot
    from aiogram.client.session.aiohttp import AiohttpSession
    from aiogram.client.telegram import TelegramAPIServer
    from aiohttp import web

    from medre.adapters.telegram import session

    action_requests = []
    close_poll = asyncio.Event()

    async def endpoint(request):
        method = request.match_info["method"].lower()
        data = await request.post()
        if method == "getme":
            result = {
                "id": 99,
                "is_bot": True,
                "first_name": "Fixture",
                "can_join_groups": True,
                "can_read_all_group_messages": True,
                "supports_guest_queries": False,
                "supports_inline_queries": False,
                "needs_inline_query_location": False,
                "can_connect_to_business": False,
                "has_main_web_app": False,
                "has_topics_enabled": False,
                "allows_users_to_create_topics": False,
                "has_topic_sidebar": False,
                "can_manage_bots": False,
                "supports_join_request_queries": False,
            }
        elif method == "getwebhookinfo":
            result = {
                "url": "",
                "has_custom_certificate": False,
                "pending_update_count": 0,
            }
        elif method == "getupdates":
            if data.get("offset") is None:
                result = []
            else:
                await close_poll.wait()
                result = []
        elif method == "sendchataction":
            action_requests.append(dict(data))
            result = True
        else:
            raise web.HTTPNotFound()
        return web.json_response({"ok": True, "result": result})

    server = web.Application()
    server.router.add_post("/bot{token}/{method}", endpoint)
    runner = web.AppRunner(server, shutdown_timeout=1)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        port = runner.addresses[0][1]
        api = TelegramAPIServer.from_base(f"http://127.0.0.1:{port}")
        monkeypatch.setattr(
            session, "Bot", lambda token: Bot(token, session=AiohttpSession(api=api))
        )
        adapter = TelegramAdapter(
            TelegramConfig("telegram_bridge", (ADDRESS,), "99:loopback-fixture")
        )
        await adapter.start(context(admit_inbound=AsyncMock()))
        try:
            await adapter.send_typing(
                TypingUpdate(TypingTarget("telegram_bridge", ADDRESS), 30.0)
            )
            assert action_requests[0]["chat_id"] == str(CHAT)
            assert action_requests[0]["action"] == "typing"
            assert action_requests[0]["message_thread_id"] == str(TOPIC)
        finally:
            close_poll.set()
            await adapter.stop()
    finally:
        await runner.cleanup()


@pytest.mark.parametrize(
    "reply_to", [21, TOPIC], ids=["same-topic-reply", "topic-root-link"]
)
async def test_inbound_reply_encodes_a_typed_relation(bot, reply_to):
    blocked = asyncio.Event()

    async def poll(*, timeout, **_):
        if timeout == 1:
            return [update(31, reply_to=reply_to)]
        blocked.set()
        await asyncio.Event().wait()

    bot.get_updates.side_effect = poll
    admitted = []

    async def admit(event, provenance, *, attachment=None):
        admitted.append(event)
        return AdmissionResult(event.event_id, True, provenance, "pending")

    adapter = TelegramAdapter(
        TelegramConfig("telegram_bridge", (ADDRESS,), "example-secret")
    )
    await adapter.start(context(admit_inbound=admit))
    try:
        async with asyncio.timeout(4):
            await blocked.wait()
        assert len(admitted) == 1
        event = admitted[0]
        assert event.event_id == f"telegram:telegram_bridge:{CHAT}:31"
        assert event.source_native_ref == NativeRef(
            "telegram_bridge", str(CHAT), "31", str(TOPIC)
        )
        assert event.payload == {"text": "Example text"}
        assert len(event.relations) == 1
        relation = event.relations[0]
        assert relation.relation_type == "reply"
        assert relation.target_event_id is None
        assert relation.target_fact is None
        assert relation.target_native_ref == NativeRef(
            "telegram_bridge", str(CHAT), str(reply_to), None
        )
    finally:
        await adapter.stop()


async def test_inbound_external_reply_targets_another_forum_topic(bot):
    blocked = asyncio.Event()

    async def poll(*, timeout, **_):
        if timeout == 1:
            return [update(31, external_reply=61)]
        blocked.set()
        await asyncio.Event().wait()

    bot.get_updates.side_effect = poll
    admitted = []

    async def admit(event, provenance, *, attachment=None):
        admitted.append(event)
        return AdmissionResult(event.event_id, True, provenance, "pending")

    adapter = TelegramAdapter(
        TelegramConfig("telegram_bridge", (ADDRESS,), "example-secret")
    )
    await adapter.start(context(admit_inbound=admit))
    try:
        async with asyncio.timeout(4):
            await blocked.wait()
        assert len(admitted) == 1
        event = admitted[0]
        assert event.source_native_ref == NativeRef(
            "telegram_bridge", str(CHAT), "31", str(TOPIC)
        )
        assert len(event.relations) == 1
        relation = event.relations[0]
        assert relation.relation_type == "reply"
        assert relation.target_event_id is None
        assert relation.target_fact is None
        assert relation.target_native_ref == NativeRef(
            "telegram_bridge", str(CHAT), "61", None
        )
    finally:
        await adapter.stop()


# ---------------------------------------------------------------------------
# Attachment leg: bounded fetch, media delivery, and the SDK wire
# ---------------------------------------------------------------------------


def make_session(bot):
    import logging

    from medre.adapters.telegram.session import TelegramSession

    return TelegramSession("example-secret", logging.getLogger(__name__))


async def test_media_gate_admits_file_updates_and_drops_medialess_messages(bot):
    from medre.adapters.telegram.session import carries_media

    session = make_session(bot)
    seen = []

    async def on_update(update):
        seen.append(update)

    await session._admit_update(media_update(81, document=DOCUMENT_WIRE), on_update)
    assert seen and seen[0].message.document.file_id == "doc-file-id"
    seen.clear()
    await session._admit_update(media_update(82), on_update)
    assert seen == []
    assert carries_media(media_update(83, document=DOCUMENT_WIRE).message)


async def test_document_update_admits_attachment_bytes_end_to_end(bot):
    from hashlib import sha256 as sha256_hex

    from medre.core.events import EventKind
    from medre.core.ingress.types import AdmissionResult, InboundAttachmentContent

    bot.get_file.return_value = telegram_file()
    streams = []

    async def stream(url=None, timeout=30, chunk_size=65536, raise_for_status=True):
        streams.append(url)
        yield b"hel"
        yield b"lo"

    bot.session.stream_content = stream
    captured = {}
    admitted = asyncio.Event()

    async def admit(event, provenance, *, attachment=None):
        captured["event"] = event
        captured["provenance"] = provenance
        captured["attachment"] = attachment
        admitted.set()
        return AdmissionResult(event.event_id, True, provenance, "pending")

    adapter = TelegramAdapter(
        TelegramConfig("telegram_bridge", (ADDRESS,), "example-secret")
    )
    await adapter.start(context(admit_inbound=admit, attachments=attachment_seam_sdk()))
    updates = [
        media_update(83, topic=TOPIC, document=DOCUMENT_WIRE, caption="take this")
    ]
    batched = asyncio.Event()

    async def poll(*, timeout, **_):
        if batched.is_set():
            await asyncio.Event().wait()
        batched.set()
        return updates

    bot.get_updates.side_effect = poll
    try:
        await asyncio.wait_for(batched.wait(), 4)
        # Synchronize on the admission under test, not on a wall-clock
        # guess about how long the media gate, fetch, and hashing take.
        await asyncio.wait_for(admitted.wait(), 4)
    finally:
        await adapter.stop()
    event = captured["event"]
    assert event.event_kind == EventKind.MESSAGE_FILE
    assert event.payload["text"] == "take this"
    assert event.payload["attachment"]["size_bytes"] == 5
    attachment = captured["attachment"]
    assert isinstance(attachment, InboundAttachmentContent)
    assert attachment.data == b"hello"
    assert attachment.declared_size == 5
    assert event.metadata.native.data["telegram"]["sha256"] == (
        sha256_hex(b"hello").hexdigest()
    )
    assert streams == ["https://file.example/documents/file_1.txt"]
    bot.get_file.assert_awaited_with("doc-file-id", request_timeout=5)


async def test_fetch_attachment_streams_the_bounded_file(bot):
    from medre.adapters.telegram.session import DOWNLOAD_CHUNK_BYTES

    session = make_session(bot)
    bot.get_file.return_value = telegram_file()
    calls = []

    async def stream(url=None, timeout=30, chunk_size=65536, raise_for_status=True):
        calls.append({"url": url, "chunk_size": chunk_size})
        yield b"hello"
        yield b"world"

    bot.session.stream_content = stream
    data = await session.fetch_attachment(
        "doc-file-id", max_bytes=32, timeout_seconds=5.0
    )
    assert data == b"helloworld"
    assert calls == [
        {
            "url": "https://file.example/documents/file_1.txt",
            "chunk_size": DOWNLOAD_CHUNK_BYTES,
        }
    ]


async def test_fetch_attachment_rounds_a_fractional_budget_up(bot):
    session = make_session(bot)
    bot.get_file.return_value = telegram_file()

    async def stream(url=None, timeout=30, chunk_size=65536, raise_for_status=True):
        yield b"hello"

    bot.session.stream_content = stream
    await session.fetch_attachment("doc-file-id", max_bytes=32, timeout_seconds=1.9)
    # request_timeout bounds the whole SDK transfer, so a fractional
    # budget rounds up rather than truncating the caller's deadline away.
    bot.get_file.assert_awaited_with("doc-file-id", request_timeout=2)


async def test_fetch_attachment_refuses_past_the_byte_cap(bot):
    session = make_session(bot)
    bot.get_file.return_value = telegram_file()
    consumed = []

    async def stream(url=None, timeout=30, chunk_size=65536, raise_for_status=True):
        # The third chunk sits beyond the cap and must never be consumed:
        # the fetch has to stop reading at the cap instead of checking the
        # buffer size only after the whole stream was buffered.
        for piece in (b"12345", b"67890", b"UNREACHED"):
            consumed.append(piece)
            yield piece

    bot.session.stream_content = stream
    from medre.adapters.telegram.adapter import AttachmentFetchRefused

    with pytest.raises(AttachmentFetchRefused) as refused:
        await session.fetch_attachment("doc-file-id", max_bytes=5, timeout_seconds=5.0)
    assert refused.value.reason == "oversized"
    assert consumed == [b"12345", b"67890"]


async def test_fetch_maps_the_api_ceiling_and_missing_sources(bot):
    from aiogram.exceptions import TelegramBadRequest

    from medre.adapters.telegram.adapter import AttachmentFetchRefused

    session = make_session(bot)
    bot.get_file.side_effect = TelegramBadRequest(
        method=None, message="Bad Request: file is too big"
    )
    with pytest.raises(AttachmentFetchRefused) as ceiling:
        await session.fetch_attachment("doc-file-id", max_bytes=10, timeout_seconds=5.0)
    assert ceiling.value.reason == "oversized"

    bot.get_file.side_effect = TelegramBadRequest(
        method=None, message="Bad Request: wrong file id"
    )
    with pytest.raises(AttachmentFetchRefused) as missing:
        await session.fetch_attachment("doc-file-id", max_bytes=10, timeout_seconds=5.0)
    assert missing.value.reason == "content_missing"

    bot.get_file.side_effect = None
    bot.get_file.return_value = telegram_file(path=None)
    with pytest.raises(AttachmentFetchRefused) as malformed:
        await session.fetch_attachment("doc-file-id", max_bytes=10, timeout_seconds=5.0)
    assert malformed.value.reason == "malformed_source"


def sent_document_message(message_id=99):
    from aiogram.types import Message

    return Message.model_validate(
        {
            "message_id": message_id,
            "chat": {"id": CHAT, "type": "supergroup"},
            "date": int(datetime.now(UTC).timestamp()),
            "document": DOCUMENT_WIRE,
            "is_topic_message": True,
            "message_thread_id": TOPIC,
        }
    )


async def test_send_attachment_documents_non_image_media(bot):
    from aiogram.types import BufferedInputFile
    from medre.core.events.attachments import AttachmentDescriptor

    session = make_session(bot)
    bot.send_document.return_value = sent_document_message()
    descriptor = AttachmentDescriptor(
        kind="file",
        filename="notes.txt",
        mime_type="text/plain",
        size_bytes=11,
        content_ref="sha256:" + "b" * 64,
    )
    outcome = await session.send_attachment(
        CHAT,
        TOPIC,
        descriptor,
        b"hello bytes",
        "the caption",
        timeout_seconds=60.0,
    )
    assert outcome.reply_degraded is False
    call = bot.send_document.await_args
    assert call.args[0] == CHAT
    upload = call.args[1]
    assert isinstance(upload, BufferedInputFile)
    assert upload.data == b"hello bytes"
    assert upload.filename == "notes.txt"
    assert call.kwargs["caption"] == "the caption"
    assert call.kwargs["message_thread_id"] == TOPIC
    assert call.kwargs["parse_mode"] is None
    assert call.kwargs["reply_parameters"] is None
    assert call.kwargs["request_timeout"] == 60


async def test_send_attachment_rounds_a_fractional_budget_up(bot):
    from medre.core.events.attachments import AttachmentDescriptor

    session = make_session(bot)
    bot.send_document.return_value = sent_document_message()
    descriptor = AttachmentDescriptor(
        kind="file",
        filename="notes.txt",
        mime_type="text/plain",
        size_bytes=11,
        content_ref="sha256:" + "d" * 64,
    )
    await session.send_attachment(
        CHAT, TOPIC, descriptor, b"hello bytes", "", timeout_seconds=1.9
    )
    call = bot.send_document.await_args
    assert call.kwargs["request_timeout"] == 2


async def test_send_attachment_routes_images_to_the_photo_method(bot):
    from aiogram.types import BufferedInputFile
    from medre.core.events.attachments import AttachmentDescriptor

    session = make_session(bot)
    bot.send_photo.return_value = sent_document_message()
    descriptor = AttachmentDescriptor(
        kind="image",
        mime_type="image/png",
        size_bytes=11,
        width=100,
        height=60,
        content_ref="sha256:" + "c" * 64,
    )
    outcome = await session.send_attachment(
        CHAT, TOPIC, descriptor, b"png", "", timeout_seconds=60.0
    )
    call = bot.send_photo.await_args
    upload = call.args[1]
    assert isinstance(upload, BufferedInputFile)
    assert upload.filename == "image.jpg"
    assert call.kwargs["caption"] is None
    assert outcome.reply_degraded is False
    bot.send_document.assert_not_awaited()


async def test_send_attachment_routes_out_of_limit_images_to_the_document_method(bot):
    from medre.core.events.attachments import AttachmentDescriptor

    from medre.adapters.telegram.adapter import PHOTO_MAX_BYTES

    session = make_session(bot)
    bot.send_document.return_value = sent_document_message()

    # A 12 MiB JPEG fits a generic attachment policy but exceeds the
    # Bot API's 10 MB sendPhoto ceiling; sendDocument accepts it.
    oversized = AttachmentDescriptor(
        kind="image",
        mime_type="image/jpeg",
        size_bytes=PHOTO_MAX_BYTES + 1,
        content_ref="sha256:" + "c" * 64,
    )
    await session.send_attachment(
        CHAT,
        TOPIC,
        oversized,
        b"x" * (PHOTO_MAX_BYTES + 1),
        "",
        timeout_seconds=60.0,
    )

    # Telegram also bounds sendPhoto to width+height <= 10000.
    huge = AttachmentDescriptor(
        kind="image",
        mime_type="image/jpeg",
        size_bytes=1_000_000,
        width=9_000,
        height=2_000,
        content_ref="sha256:" + "d" * 64,
    )
    await session.send_attachment(CHAT, TOPIC, huge, b"x", "", timeout_seconds=60.0)

    # ... and to a width/height ratio of at most 20.
    stretched = AttachmentDescriptor(
        kind="image",
        mime_type="image/jpeg",
        size_bytes=1_000_000,
        width=400,
        height=10,
        content_ref="sha256:" + "e" * 64,
    )
    await session.send_attachment(
        CHAT, TOPIC, stretched, b"x", "", timeout_seconds=60.0
    )

    # A tiny image whose dimensions the source never declared (for
    # example a 12000x1 strip) cannot prove it fits the photo geometry,
    # so it travels as a document instead of risking a permanent
    # sendPhoto refusal.
    undeclared = AttachmentDescriptor(
        kind="image",
        mime_type="image/png",
        size_bytes=900,
        content_ref="sha256:" + "f" * 64,
    )
    await session.send_attachment(
        CHAT, TOPIC, undeclared, b"x", "", timeout_seconds=60.0
    )

    assert bot.send_document.await_count == 4
    bot.send_photo.assert_not_awaited()


async def test_send_attachment_degrades_a_missing_reply_target(bot):
    from aiogram.exceptions import TelegramBadRequest
    from medre.core.events.attachments import AttachmentDescriptor

    session = make_session(bot)
    bot.send_document.side_effect = [
        TelegramBadRequest(
            method=None, message="Bad Request: message to be replied not found"
        ),
        sent_document_message(),
    ]
    descriptor = AttachmentDescriptor(
        kind="file",
        filename="notes.txt",
        mime_type="text/plain",
        size_bytes=11,
        content_ref="sha256:" + "b" * 64,
    )
    outcome = await session.send_attachment(
        CHAT,
        TOPIC,
        descriptor,
        b"bytes",
        "the caption",
        reply_message_id=555,
        timeout_seconds=60.0,
    )
    assert outcome.reply_degraded is True
    first, second = bot.send_document.await_args_list
    assert first.kwargs["reply_parameters"].message_id == 555
    assert second.kwargs["reply_parameters"] is None
    assert second.kwargs["caption"] == "the caption"


async def test_send_attachment_composes_the_reply_fallback_into_the_degraded_caption(
    bot,
):
    from aiogram.exceptions import TelegramBadRequest
    from medre.core.events.attachments import AttachmentDescriptor

    from medre.adapters.telegram.config import REPLY_FALLBACK_TEMPLATE

    session = make_session(bot)
    bot.send_document.side_effect = [
        TelegramBadRequest(
            method=None, message="Bad Request: message to be replied not found"
        ),
        sent_document_message(),
    ]
    descriptor = AttachmentDescriptor(
        kind="file",
        filename="notes.txt",
        mime_type="text/plain",
        size_bytes=11,
        content_ref="sha256:" + "b" * 64,
    )
    outcome = await session.send_attachment(
        CHAT,
        TOPIC,
        descriptor,
        b"bytes",
        "the caption",
        reply_message_id=555,
        reply_fallback_text="Earlier topic",
        timeout_seconds=60.0,
    )
    assert outcome.reply_degraded is True
    _first, second = bot.send_document.await_args_list
    assert second.kwargs["reply_parameters"] is None
    assert second.kwargs["caption"] == REPLY_FALLBACK_TEMPLATE.format(
        quote="Earlier topic", text="the caption"
    )


async def test_send_attachment_refusals_stay_terminal(bot):
    from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
    from medre.core.contracts import AdapterPermanentError, AdapterSendError
    from medre.core.events.attachments import AttachmentDescriptor

    session = make_session(bot)
    descriptor = AttachmentDescriptor(
        kind="file", filename="n.txt", size_bytes=1, content_ref="sha256:" + "d" * 64
    )
    bot.send_document.side_effect = TelegramRetryAfter(
        method=None, message="Too Many Requests: retry after 7", retry_after=7
    )
    with pytest.raises(AdapterSendError) as retry:
        await session.send_attachment(
            CHAT, TOPIC, descriptor, b"x", "", timeout_seconds=60.0
        )
    # The raised class alone would accept a permanent subclass, so the
    # transport-directed delay must also stay retryable.
    assert retry.value.transient is True
    assert retry.value.retry_after_seconds == 7

    bot.send_document.side_effect = TelegramBadRequest(
        method=None, message="Bad Request: caption is too long"
    )
    with pytest.raises(AdapterPermanentError):
        await session.send_attachment(
            CHAT, TOPIC, descriptor, b"x", "", timeout_seconds=60.0
        )

    bot.send_document.reset_mock()
    bot.send_document.side_effect = TelegramBadRequest(
        method=None, message="Bad Request: caption is too long"
    )
    # An unrelated Bad Request with a reply target set must stay terminal:
    # retrying without reply_parameters would silently drop the reply
    # context, so the guard re-raises before any degraded re-send.
    with pytest.raises(AdapterPermanentError):
        await session.send_attachment(
            CHAT,
            TOPIC,
            descriptor,
            b"x",
            "",
            reply_message_id=555,
            timeout_seconds=60.0,
        )
    assert bot.send_document.await_count == 1
