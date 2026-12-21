"""Cross-transport sender attribution and native replies in the Telegram renderer.

The default (unset) ``relay_prefix`` composes
``[{origin_code}] {sender}/{origin_label}: `` from projected source data,
with the ``/{origin_label}`` segment omitted when no label resolved. The
origin code names the ORIGIN transport. Same-transport and unknown-origin
sources render the untagged sender; an explicit empty ``relay_prefix``
disables attribution; any other string is a strict custom template. The
Telegram character budget bounds prefix plus text, never the prefix alone.

A destination-bound reply relation renders as a native Telegram reply
pair (``reply_native_ref`` plus a budget-checked ``reply_fallback_text``)
without duplicating the inline reply prose; unresolved or wrong-scope
replies keep the readable inline fallback.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock

import pytest
from medre.core.contracts import AdapterContext, AdapterPermanentError, AdapterSendError
from medre.core.events import (
    CanonicalEvent,
    EventKind,
    EventMetadata,
    EventRelation,
    NativeMetadata,
)
from medre.core.events.canonical import NativeRef, RelationTargetFact
from medre.core.rendering.renderer import RenderingContext, RenderingResult
from msgspec.structs import replace as replace_event

from medre.adapters.telegram.config import (
    REPLY_FALLBACK_TEMPLATE,
    SAMPLE_CHANNEL,
    TelegramConfig,
)
from medre.adapters.telegram.fake import FakeTelegramAdapter
from medre.adapters.telegram.profile import CAPABILITIES
from medre.adapters.telegram.renderer import TelegramRenderer

TARGET = "tg-bridge"
CHANNEL = SAMPLE_CHANNEL
TELEGRAM_TEXT_CHARS = 4_096


def message(
    native: dict[str, object] | None = None,
    sender: str = "@sam:example.org",
    text: str = "Hello from Matrix",
) -> CanonicalEvent:
    metadata = (
        EventMetadata(native=NativeMetadata(data=native)) if native else EventMetadata()
    )
    return CanonicalEvent(
        event_id="attribution-proof",
        event_kind="message.created",
        schema_version=1,
        timestamp=datetime.now(timezone.utc),
        source_adapter="source",
        source_transport_id=sender,
        source_channel_id="!room:example.org",
        parent_event_id=None,
        lineage=(),
        relations=(),
        payload={"text": text},
        metadata=metadata,
    )


REPLY_ID = "55"
BOUND_FACT = RelationTargetFact(
    status="bound",
    adapter=TARGET,
    native_channel_id=SAMPLE_CHANNEL,
    native_message_id=REPLY_ID,
    direction="outbound",
)
OUT_OF_SCOPE_FACT = RelationTargetFact(status="out_of_scope")
WRONG_ADAPTER_FACT = RelationTargetFact(
    status="bound",
    adapter="other-bridge",
    native_channel_id=SAMPLE_CHANNEL,
    native_message_id=REPLY_ID,
)
WRONG_CHAT_FACT = RelationTargetFact(
    status="bound",
    adapter=TARGET,
    native_channel_id="-1009999999999",
    native_message_id=REPLY_ID,
)
MALFORMED_ID_FACT = RelationTargetFact(
    status="bound",
    adapter=TARGET,
    native_channel_id=SAMPLE_CHANNEL,
    native_message_id="055",
    direction="outbound",
)


def reply_relation(fact: RelationTargetFact | None = BOUND_FACT) -> EventRelation:
    return EventRelation(
        relation_type="reply",
        target_event_id="tg-target",
        target_native_ref=NativeRef(TARGET, SAMPLE_CHANNEL, REPLY_ID),
        key=None,
        fallback_text="Earlier topic",
        metadata={},
        target_fact=fact,
    )


def project(**fields: Any):
    def _project(*a: Any, **kw: Any) -> dict[str, str | None]:
        return {"source_sender_label": "River", **fields}

    return _project


@pytest.fixture
def renderer(monkeypatch):
    monkeypatch.setattr(
        "medre.adapters.telegram.renderer.project_source_fields",
        project(source_platform="matrix"),
    )
    return TelegramRenderer(configs={TARGET: TelegramConfig(TARGET, (CHANNEL,))})


async def render(renderer, event=None, **ctx_overrides):
    ctx: dict[str, object] = {"delivery_strategy": "direct"}
    ctx.update(ctx_overrides)
    return await renderer.render(
        message() if event is None else event,
        RenderingContext(
            target_adapter=TARGET,
            target_platform="telegram",
            **ctx,
        ),
    )


def test_non_chat_message_kinds_stay_unrendered_for_text_gates(renderer):
    event = replace_event(message(), event_kind=EventKind.SYSTEM_AUDIT)
    ctx = RenderingContext(
        target_adapter=TARGET,
        target_platform="telegram",
        delivery_strategy="direct",
    )
    assert not renderer.can_render(event, ctx)
    assert renderer.can_render(message(), ctx)


def test_file_events_select_the_renderer(renderer):
    event = file_event({"text": "the doc", "attachment": retained_descriptor_payload()})
    ctx = RenderingContext(
        target_adapter=TARGET,
        target_platform="telegram",
        delivery_strategy="direct",
    )
    assert renderer.can_render(event, ctx)


async def test_matrix_source_renders_origin_code_with_label(renderer):
    result = await render(renderer, source_origin_label="MatrixRoom")
    assert result.payload["text"] == "[MA] River/MatrixRoom: Hello from Matrix"
    assert result.metadata["relay_prefix_rendered"] == "[MA] River/MatrixRoom: "
    assert result.metadata["relay_prefix_template"] == "[MA] {sender}/{origin_label}: "


async def test_presence_keeps_the_event_description(renderer):
    event = replace_event(
        message(),
        event_kind="presence.changed",
        payload={"user": "River", "status": "away"},
    )
    assert (await render(renderer, event)).payload[
        "text"
    ] == "[MA] River: River is now away"


async def test_direct_delivery_keeps_relation_context(renderer):
    event = replace_event(
        message(),
        relations=(
            EventRelation(
                relation_type="thread",
                target_event_id="earlier",
                target_native_ref=None,
                key=None,
                fallback_text="Earlier topic",
            ),
        ),
    )
    result = await render(renderer, event)
    assert result.fallback_applied == "relation_thread"
    assert (
        result.payload["text"]
        == "[MA] River: [thread on: Earlier topic] Hello from Matrix"
    )


async def test_prefix_and_message_share_the_utf8_byte_budget(renderer):
    event = message(text="🌍🌍")
    limit = len("[MA] River: 🌍".encode("utf-8"))
    result = await render(renderer, event, max_text_bytes=limit)
    assert result.payload["text"] == "[MA] River: 🌍"
    assert result.truncated


async def test_attribution_does_not_supply_a_missing_body(renderer):
    assert (await render(renderer, message(text=""))).payload["text"] == ""


async def test_matrix_source_without_label_omits_the_label_segment(renderer):
    result = await render(renderer)
    assert result.payload["text"] == "[MA] River: Hello from Matrix"
    assert result.metadata["relay_prefix_template"] == "[MA] {sender}: "


async def test_mesh_source_carries_its_own_origin_tag(renderer, monkeypatch):
    monkeypatch.setattr(
        "medre.adapters.telegram.renderer.project_source_fields",
        project(source_platform="meshtastic"),
    )
    result = await render(renderer, source_origin_label="AptMesh")
    assert result.payload["text"] == "[MT] River/AptMesh: Hello from Matrix"


async def test_telegram_source_renders_untagged(renderer, monkeypatch):
    monkeypatch.setattr(
        "medre.adapters.telegram.renderer.project_source_fields",
        project(source_platform="telegram"),
    )
    result = await render(renderer, source_origin_label="MatrixRoom")
    assert result.payload["text"] == "River: Hello from Matrix"


async def test_simplexchat_source_renders_the_sc_origin_tag(renderer, monkeypatch):
    monkeypatch.setattr(
        "medre.adapters.telegram.renderer.project_source_fields",
        project(source_platform="simplexchat"),
    )
    result = await render(renderer, source_origin_label="SimpleX Group")
    assert result.payload["text"] == "[SC] River/SimpleX Group: Hello from Matrix"


async def test_unknown_origin_renders_the_bare_sender(renderer, monkeypatch):
    monkeypatch.setattr(
        "medre.adapters.telegram.renderer.project_source_fields",
        project(source_platform=None),
    )
    result = await render(renderer, source_origin_label="MatrixRoom")
    assert result.payload["text"] == "River: Hello from Matrix"


async def test_empty_prefix_disables_attribution(renderer):
    renderer._configs[TARGET] = replace(renderer._configs[TARGET], relay_prefix="")
    result = await render(renderer, source_origin_label="MatrixRoom")
    assert result.payload["text"] == "Hello from Matrix"
    assert not any(key.startswith("relay_prefix_") for key in result.metadata)


async def test_custom_template_is_strict(renderer, monkeypatch):
    monkeypatch.setattr(
        "medre.adapters.telegram.renderer.project_source_fields",
        project(source_sender_label="Riverside"),
    )
    renderer._configs[TARGET] = replace(
        renderer._configs[TARGET], relay_prefix="{sender5}: "
    )
    result = await render(renderer, source_origin_label="MatrixRoom")
    assert result.payload["text"] == "River: Hello from Matrix"


async def test_custom_template_rejects_unknown_placeholders(renderer):
    renderer._configs[TARGET] = replace(
        renderer._configs[TARGET], relay_prefix="{unsupported}: "
    )
    with pytest.raises(ValueError, match="Invalid relay_prefix"):
        await render(renderer)


async def test_prefix_counts_against_the_char_budget(renderer):
    result = await render(renderer, max_text_chars=30, source_origin_label="MatrixRoom")
    text = result.payload["text"]
    assert text.startswith("[MA] River/MatrixRoom: ")
    assert len(text) <= 30
    assert result.metadata["truncated"]
    assert result.metadata["max_text_chars"] == 30


async def test_telegram_bound_bounds_the_composed_body(renderer):
    long_text = "x" * 5_000
    bounded = await renderer.render(
        message(text=long_text),
        RenderingContext(
            target_adapter=TARGET,
            target_platform="telegram",
            delivery_strategy="direct",
            source_origin_label="MatrixRoom",
        ),
    )
    text = bounded.payload["text"]
    assert text.startswith("[MA] River/MatrixRoom: ")
    assert len(text) == TELEGRAM_TEXT_CHARS
    assert bounded.metadata["truncated"]
    assert bounded.metadata["max_text_chars"] == TELEGRAM_TEXT_CHARS


def test_config_relay_prefix_default_selects_composed_attribution():
    config = TelegramConfig(TARGET, (CHANNEL,)).validate()
    assert config.relay_prefix is None
    assert config.origin_label == ""
    assert replace(config, relay_prefix=None).validate().relay_prefix is None
    assert replace(config, relay_prefix="").validate().relay_prefix == ""


def test_config_relay_prefix_template_validation():
    with pytest.raises(ValueError, match="Invalid relay_prefix"):
        replace(
            TelegramConfig(TARGET, (CHANNEL,)), relay_prefix="{unsupported}"
        ).validate()
    with pytest.raises(ValueError, match="relay_prefix"):
        replace(TelegramConfig(TARGET, (CHANNEL,)), relay_prefix=True).validate()


@pytest.mark.parametrize(
    "budget",
    [
        {"max_text_chars": len("[MA] River: ")},
        {"max_text_bytes": len("[MA] River: ") + 1},
    ],
)
async def test_budget_cannot_leave_only_attribution(renderer, budget):
    with pytest.raises(ValueError, match="no room for the message body"):
        await render(renderer, message(text="🌍"), **budget)


async def test_unusable_sender_leaves_no_prefix_metadata(renderer, monkeypatch):
    from medre.core.rendering.attribution import RelayAttribution

    monkeypatch.setattr(
        "medre.adapters.telegram.renderer.resolve_relay_attribution",
        lambda *args, **kwargs: RelayAttribution(
            source_platform="matrix",
            source_sender_label="\x07",
            source_sender_short_label="   ",
        ),
    )
    result = await render(renderer)
    assert result.payload["text"] == "Hello from Matrix"
    assert not any(key.startswith("relay_prefix_") for key in result.metadata)


# ---------------------------------------------------------------------------
# Native reply parity
# ---------------------------------------------------------------------------


async def test_bound_reply_represents_the_relation_natively(renderer):
    event = replace_event(message(), relations=(reply_relation(),))
    result = await render(renderer, event, target_channel=CHANNEL)
    assert result.payload["text"] == "[MA] River: Hello from Matrix"
    assert result.payload["reply_native_ref"] == REPLY_ID
    assert result.payload["reply_fallback_text"] == "Earlier topic"
    assert result.fallback_applied is None


async def test_bound_reply_keeps_the_kind_specific_text(renderer):
    event = replace_event(
        message(),
        event_kind=EventKind.PRESENCE_CHANGED,
        payload={"user": "River", "status": "away"},
        relations=(reply_relation(),),
    )
    result = await render(renderer, event, target_channel=CHANNEL)
    # Core's kind-specific extraction describes presence events; the bound
    # reply rides the native ref instead of degrading the description away.
    assert result.payload["text"] == "[MA] River: River is now away"
    assert result.payload["reply_native_ref"] == REPLY_ID
    assert "[replying to:" not in result.payload["text"]


@pytest.mark.parametrize(
    "fact",
    [
        OUT_OF_SCOPE_FACT,
        None,
        WRONG_ADAPTER_FACT,
        WRONG_CHAT_FACT,
        MALFORMED_ID_FACT,
    ],
)
async def test_unresolved_reply_keeps_the_inline_fallback(renderer, fact):
    event = replace_event(message(), relations=(reply_relation(fact),))
    result = await render(renderer, event, target_channel=CHANNEL)
    assert result.payload == {
        "text": "[MA] River: [replying to: Earlier topic] Hello from Matrix"
    }
    assert result.fallback_applied == "relation_reply"


async def test_bound_reply_keeps_the_inline_fallback_across_topic_scopes(renderer):
    # A chat-only fact never renders a topic route's native reply and a
    # topic-scoped fact never renders a chat-only route's native reply:
    # each route declares its exact topic scope, and a target bound in
    # the other scope keeps the readable inline prefix instead.
    bare = replace_event(message(), relations=(reply_relation(),))
    topic_route = await render(renderer, bare, target_channel=f"{SAMPLE_CHANNEL}/7")
    assert "reply_native_ref" not in topic_route.payload
    assert "[replying to: Earlier topic]" in topic_route.payload["text"]
    assert topic_route.fallback_applied == "relation_reply"
    topic_scoped = RelationTargetFact(
        status="bound",
        adapter=TARGET,
        native_channel_id=SAMPLE_CHANNEL,
        native_message_id=REPLY_ID,
        native_thread_id="7",
        direction="outbound",
    )
    bare_route = await render(
        renderer,
        replace_event(message(), relations=(reply_relation(topic_scoped),)),
        target_channel=CHANNEL,
    )
    assert "reply_native_ref" not in bare_route.payload
    assert "[replying to: Earlier topic]" in bare_route.payload["text"]
    assert bare_route.fallback_applied == "relation_reply"


async def test_reply_needs_exactly_one_reply_relation(renderer):
    event = replace_event(message(), relations=(reply_relation(), reply_relation()))
    result = await render(renderer, event, target_channel=CHANNEL)
    assert "reply_native_ref" not in result.payload
    assert "[replying to: Earlier topic]" in result.payload["text"]


async def test_strategy_fallback_never_resolves_a_native_reply(renderer):
    event = replace_event(message(), relations=(reply_relation(),))
    result = await render(
        renderer,
        event,
        delivery_strategy="fallback_text",
        target_channel=CHANNEL,
    )
    assert "reply_native_ref" not in result.payload
    assert result.fallback_applied == "strategy_fallback_text"
    assert "[replying to: Earlier topic]" in result.payload["text"]


async def test_reply_fallback_text_stays_within_the_char_budget(renderer):
    long_quote = "quote " * 20
    relation = replace_event(reply_relation(), fallback_text=long_quote)
    event = replace_event(message(), relations=(relation,))
    result = await render(renderer, event, max_text_chars=60, target_channel=CHANNEL)
    text = result.payload["text"]
    quote = result.payload["reply_fallback_text"]
    wrapper = len(REPLY_FALLBACK_TEMPLATE.format(quote="", text=""))
    # The degraded re-send wraps the budgeted quote in front of the body,
    # so the wrapper itself must fit the budget by construction.
    assert len(text) + len(quote) + wrapper <= 60
    assert len(quote) < len(long_quote)
    assert result.metadata["reply_fallback_truncated"] is True


async def test_oversized_bound_body_leaves_the_composed_fallback_in_budget(renderer):
    event = replace_event(message(text="x" * 120), relations=(reply_relation(),))
    result = await render(renderer, event, max_text_chars=60, target_channel=CHANNEL)
    composed = REPLY_FALLBACK_TEMPLATE.format(
        quote=result.payload["reply_fallback_text"], text=result.payload["text"]
    )
    wrapper = len(REPLY_FALLBACK_TEMPLATE.format(quote="", text=""))
    # The body yields to the reserved wrapper before truncation, so the
    # composed degraded re-send the delivery gate checks stays within budget
    # and the quote keeps whatever budget remains.
    assert len(composed) <= 60
    assert len(result.payload["text"]) == 60 - wrapper
    assert result.payload["reply_fallback_text"] == ""
    assert result.metadata["reply_fallback_truncated"] is True


async def test_bound_reply_fallback_fits_the_utf8_byte_budget(renderer):
    relation = replace_event(reply_relation(), fallback_text="🌊" * 20)
    event = replace_event(message(text="🌍" * 13), relations=(relation,))
    result = await render(renderer, event, max_text_bytes=102, target_channel=CHANNEL)
    composed = REPLY_FALLBACK_TEMPLATE.format(
        quote=result.payload["reply_fallback_text"], text=result.payload["text"]
    )
    prefix_bytes = len("[MA] River: ".encode())
    wrapper_bytes = len(REPLY_FALLBACK_TEMPLATE.format(quote="", text="").encode())
    # The body keeps its bytes; the quote is cut to the byte remainder on a
    # character boundary (whole 4-byte code points, never a partial one).
    assert len(result.payload["text"].encode()) == prefix_bytes + 13 * 4
    assert result.payload["reply_fallback_text"] == "🌊" * 5
    assert len(composed.encode()) <= 102
    assert len(composed.encode()) == wrapper_bytes + prefix_bytes + 13 * 4 + 5 * 4
    assert result.metadata["reply_fallback_truncated"] is True


async def test_oversized_bound_body_yields_bytes_to_the_fallback_wrapper(renderer):
    event = replace_event(message(text="🌍" * 20), relations=(reply_relation(),))
    result = await render(renderer, event, max_text_bytes=80, target_channel=CHANNEL)
    composed = REPLY_FALLBACK_TEMPLATE.format(
        quote=result.payload["reply_fallback_text"], text=result.payload["text"]
    )
    # The wrapper's 16 bytes are reserved before the body is truncated, so
    # the composed degraded re-send the delivery gate checks fits the budget.
    assert len(result.payload["text"].encode()) == len("[MA] River: ") + 13 * 4
    assert result.payload["reply_fallback_text"] == ""
    assert len(composed.encode()) <= 80
    assert result.metadata["reply_fallback_truncated"] is True


async def test_budget_below_the_fallback_wrapper_rejects_the_bound_reply(renderer):
    renderer._configs[TARGET] = replace(renderer._configs[TARGET], relay_prefix="")
    event = file_event(
        {"text": "", "attachment": retained_descriptor_payload()},
        relations=(reply_relation(),),
    )
    # The degraded re-send for a refused reply target carries the fixed
    # wrapper alone, so a budget smaller than that wrapper can never
    # deliver the bound reply in budget: the renderer rejects the payload
    # instead of emitting an empty caption that grows past the budget.
    with pytest.raises(ValueError, match="reply fallback wrapper"):
        await render(renderer, event, max_text_chars=8, target_channel=CHANNEL)
    with pytest.raises(ValueError, match="reply fallback wrapper"):
        await render(renderer, event, max_text_bytes=8, target_channel=CHANNEL)


async def test_unrepresented_relations_still_report_their_fallback(renderer):
    thread_relation = EventRelation(
        relation_type="thread",
        target_event_id="earlier",
        target_native_ref=None,
        key=None,
        fallback_text="Earlier topic",
    )
    event = replace_event(message(), relations=(reply_relation(), thread_relation))
    result = await render(renderer, event, target_channel=CHANNEL)
    assert result.payload["reply_native_ref"] == REPLY_ID
    assert "[thread on: Earlier topic]" in result.payload["text"]
    assert result.fallback_applied == "relation_thread"


# ---------------------------------------------------------------------------
# Fake and capability coherence
# ---------------------------------------------------------------------------


async def started_fake(chat_allowlist: tuple[str, ...] = (SAMPLE_CHANNEL,)):
    fake = FakeTelegramAdapter("tg-fake", chat_allowlist=chat_allowlist)
    ctx = AdapterContext(
        adapter_id="tg-fake",
        publish_inbound=AsyncMock(),
        logger=logging.getLogger(__name__),
        clock=lambda: datetime.now(timezone.utc),
        shutdown_event=asyncio.Event(),
    )
    await fake.start(ctx)
    return fake


def test_capability_declares_native_replies_shared_by_fake_and_real():
    assert CAPABILITIES.replies == "native"


async def test_fake_health_carries_the_shared_declaration():
    fake = await started_fake()
    try:
        assert (await fake.health_check()).capabilities is CAPABILITIES
    finally:
        await fake.stop()


def test_fake_event_can_carry_a_reply_relation():
    fake = FakeTelegramAdapter("tg-fake")
    event = fake.make_event(
        text="hello", event_kind="message.text", reply_to_native_id="77"
    )
    assert event.event_id.startswith(f"telegram:tg-fake:{SAMPLE_CHANNEL}:")
    assert len(event.relations) == 1
    relation = event.relations[0]
    assert relation.relation_type == "reply"
    assert relation.target_event_id is None
    assert relation.target_fact is None
    assert relation.target_native_ref == NativeRef("tg-fake", SAMPLE_CHANNEL, "77")


async def test_fake_ingress_and_delivery_share_one_id_allocator():
    fake = await started_fake()
    try:
        delivered = await fake.deliver(
            RenderingResult("src", "tg-fake", SAMPLE_CHANNEL, {"text": "hi"})
        )
        event = fake.make_event(text="hello", event_kind="message.text")
        ingress_id = event.source_native_ref.native_message_id
        assert ingress_id.isascii() and ingress_id.isdigit() and int(ingress_id) > 0
        assert ingress_id != delivered.native_message_id
    finally:
        await fake.stop()


def test_fake_instances_of_one_adapter_continue_one_id_namespace():
    first = FakeTelegramAdapter("tg-fake")
    second = FakeTelegramAdapter("tg-fake")
    seeded = first.make_event(text="hello", event_kind="message.text")
    replayed = second.make_event(text="hello", event_kind="message.text")
    # A new instance continues the adapter's module-level namespace instead
    # of restarting at 1, so the canonical event IDs never collide.
    assert (
        seeded.source_native_ref.native_message_id
        != replayed.source_native_ref.native_message_id
    )
    assert seeded.event_id != replayed.event_id


async def test_fake_deliver_records_and_accepts_native_reaction_payloads():
    fake = await started_fake()
    try:
        handoff = await fake.deliver(
            RenderingResult(
                "src",
                "tg-fake",
                SAMPLE_CHANNEL,
                {"reaction_native_ref": "77", "reaction_emoji": "👍"},
            )
        )
        assert handoff.native_message_id is None
        assert handoff.metadata == {"telegram": {"reaction_applied": True}}
        assert fake.sent_reactions == [(int(SAMPLE_CHANNEL), 77, "👍")]
    finally:
        await fake.stop()


async def test_fake_deliver_shares_the_real_payload_contract():
    fake = await started_fake()
    try:
        handoff = await fake.deliver(
            RenderingResult(
                "src",
                "tg-fake",
                SAMPLE_CHANNEL,
                {
                    "text": "hi",
                    "reply_native_ref": REPLY_ID,
                    "reply_fallback_text": "Earlier topic",
                },
            )
        )
        assert handoff.native_channel_id == SAMPLE_CHANNEL
        with pytest.raises(AdapterPermanentError, match="unexpected"):
            await fake.deliver(
                RenderingResult(
                    "src", "tg-fake", SAMPLE_CHANNEL, {"text": "hi", "bogus": True}
                )
            )
    finally:
        await fake.stop()


async def test_fake_deliver_refuses_an_unconfigured_destination():
    fake = await started_fake()
    try:
        with pytest.raises(AdapterPermanentError, match="allowed chat or topic"):
            await fake.deliver(
                RenderingResult("src", "tg-fake", "-1001234567899", {"text": "hi"})
            )
        with pytest.raises(AdapterPermanentError, match="allowed chat or topic"):
            await fake.deliver(RenderingResult("src", "tg-fake", None, {"text": "hi"}))
        assert fake.sent_reactions == []
    finally:
        await fake.stop()


async def test_fake_deliver_refuses_an_empty_or_oversized_body():
    fake = await started_fake()
    try:
        with pytest.raises(AdapterPermanentError, match="nonempty"):
            await fake.deliver(
                RenderingResult("src", "tg-fake", SAMPLE_CHANNEL, {"text": "  "})
            )
        with pytest.raises(AdapterPermanentError, match="4096"):
            await fake.deliver(
                RenderingResult("src", "tg-fake", SAMPLE_CHANNEL, {"text": "x" * 4097})
            )
        assert fake.sent_reactions == []
    finally:
        await fake.stop()


async def test_fake_deliver_refuses_an_over_budget_reply_fallback():
    # The combined reply fallback message the wire call would carry must fit
    # the same 4096-character budget the real adapter enforces.
    fake = await started_fake()
    try:
        with pytest.raises(AdapterPermanentError, match="reply"):
            await fake.deliver(
                RenderingResult(
                    "src",
                    "tg-fake",
                    SAMPLE_CHANNEL,
                    {
                        "text": "hi",
                        "reply_native_ref": REPLY_ID,
                        "reply_fallback_text": "x" * 5000,
                    },
                )
            )
        assert fake.sent_reactions == []
    finally:
        await fake.stop()


async def test_fake_deliver_splits_topic_addresses_like_the_real_adapter():
    fake = await started_fake((SAMPLE_CHANNEL, f"{SAMPLE_CHANNEL}/7"))
    try:
        handoff = await fake.deliver(
            RenderingResult("src", "tg-fake", f"{SAMPLE_CHANNEL}/7", {"text": "hi"})
        )
        assert handoff.native_channel_id == SAMPLE_CHANNEL
        assert handoff.native_thread_id == "7"
        plain = await fake.deliver(
            RenderingResult("src", "tg-fake", SAMPLE_CHANNEL, {"text": "hi"})
        )
        assert plain.native_channel_id == SAMPLE_CHANNEL
        assert plain.native_thread_id is None
    finally:
        await fake.stop()


# ---------------------------------------------------------------------------
# Transient typing port
# ---------------------------------------------------------------------------


def typing_update(
    channel: str, *, typing: bool = True, timeout_seconds: float | None = None
):
    from medre.core.contracts.typing import TypingTarget, TypingUpdate

    # A zero timeout is the core-side clear; a positive timeout carries the
    # desired indicator lifetime.
    if timeout_seconds is None:
        timeout_seconds = 30.0 if typing else 0.0
    return TypingUpdate(TypingTarget("tg-fake", channel), timeout_seconds)


async def test_fake_typing_records_the_native_chat_action():
    # The topic address is an explicitly configured destination here, like
    # the bare chat.
    fake = await started_fake((SAMPLE_CHANNEL, f"{SAMPLE_CHANNEL}/7"))
    try:
        await fake.send_typing(typing_update(SAMPLE_CHANNEL))
        assert fake.sent_typing == [(int(SAMPLE_CHANNEL), None)]
        await fake.send_typing(typing_update(f"{SAMPLE_CHANNEL}/7"))
        assert fake.sent_typing[-1] == (int(SAMPLE_CHANNEL), 7)
    finally:
        await fake.stop()


async def test_fake_typing_skips_a_lease_shorter_than_the_indicator_lifetime():
    fake = await started_fake()
    try:
        # The chat action holds the indicator for about five seconds and
        # cannot be stopped, so the shorter lease makes no call.
        await fake.send_typing(typing_update(SAMPLE_CHANNEL, timeout_seconds=1.0))
        assert fake.sent_typing == []
    finally:
        await fake.stop()


async def test_fake_typing_refuses_an_unconfigured_destination():
    fake = await started_fake()
    try:
        # A valid but unconfigured topic refuses at the destination gate,
        # before the parse and before the clear handling.
        with pytest.raises(AdapterPermanentError, match="chat or topic"):
            await fake.send_typing(typing_update(f"{SAMPLE_CHANNEL}/7"))
        with pytest.raises(AdapterPermanentError, match="chat or topic"):
            await fake.send_typing(typing_update(f"{SAMPLE_CHANNEL}/7", typing=False))
        assert fake.sent_typing == []
    finally:
        await fake.stop()


async def test_fake_typing_stopped_refuses_and_records_nothing():
    # The stopped fake refuses like the real adapter's unavailable session:
    # a transient send error, not the permanent subclass.
    fake = FakeTelegramAdapter("tg-fake")
    with pytest.raises(AdapterSendError, match="stopped") as refused:
        await fake.send_typing(typing_update(SAMPLE_CHANNEL))
    assert type(refused.value) is AdapterSendError
    assert fake.sent_typing == []


async def test_fake_deliver_stopped_refuses_and_records_nothing():
    fake = FakeTelegramAdapter("tg-fake")
    with pytest.raises(AdapterSendError, match="stopped") as refused:
        await fake.deliver(
            RenderingResult("src", "tg-fake", SAMPLE_CHANNEL, {"text": "hi"})
        )
    assert type(refused.value) is AdapterSendError
    assert fake.sent_reactions == []


async def test_fake_typing_refuses_a_foreign_adapter_target():
    fake = await started_fake()
    try:
        from medre.core.contracts.typing import TypingTarget, TypingUpdate

        with pytest.raises(AdapterSendError, match="unavailable"):
            await fake.send_typing(
                TypingUpdate(TypingTarget("other-bridge", SAMPLE_CHANNEL), 30.0)
            )
        assert fake.sent_typing == []
    finally:
        await fake.stop()


async def test_fake_typing_refuses_an_unparsable_destination():
    fake = await started_fake()
    try:
        with pytest.raises(AdapterPermanentError, match="chat or topic"):
            await fake.send_typing(typing_update("not-an-address"))
        assert fake.sent_typing == []
    finally:
        await fake.stop()


def test_capability_declares_the_transient_typing_port():
    assert CAPABILITIES.typing is True


# ---------------------------------------------------------------------------
# Native reactions
# ---------------------------------------------------------------------------

REACTION_TARGET_ID = "77"


def reaction_relation(
    fact: RelationTargetFact | None, key: str = "👍"
) -> EventRelation:
    return EventRelation(
        relation_type="reaction",
        target_event_id="tg-target",
        target_native_ref=NativeRef(TARGET, SAMPLE_CHANNEL, REACTION_TARGET_ID),
        key=key,
        fallback_text=None,
        metadata={},
        target_fact=fact,
    )


def reaction_event(
    relations: tuple[EventRelation, ...] | None = None,
    fact: RelationTargetFact | None = None,
):
    return replace_event(
        message(),
        event_kind=EventKind.MESSAGE_REACTED,
        payload={"text": ""},
        relations=(reaction_relation(fact),) if relations is None else relations,
    )


@pytest.fixture
async def bound_reaction_fact(tmp_path):
    """Produce the bound reaction fact by real binding, never by hand.

    The target canonical event and the bot's outbound Telegram copy are
    stored in real SQLiteStorage, and core's relation enricher binds the
    reaction relation for the bare chat route — the same storage-backed
    binding the delivery runner performs before rendering.
    """
    from medre.core.engine.pipeline import PipelineConfig, PipelineRunner
    from medre.core.events.bus import EventBus
    from medre.core.events.canonical import (
        CanonicalEvent,
        EventMetadata,
        NativeMessageRef,
    )
    from medre.core.planning import FallbackResolver, RelationResolver
    from medre.core.planning.relation_enricher import RelationEnricher
    from medre.core.routing import Router
    from medre.core.storage.sqlite.storage import SQLiteStorage

    target = CanonicalEvent(
        event_id="tg-target",
        event_kind=EventKind.MESSAGE_CREATED,
        schema_version=1,
        timestamp=datetime.now(timezone.utc),
        source_adapter="matrix_bridge",
        source_transport_id="@river:example.org",
        source_channel_id="!room:example.org",
        parent_event_id=None,
        lineage=(),
        relations=(),
        payload={"text": "Original body"},
        metadata=EventMetadata(),
    )
    storage = SQLiteStorage(str(tmp_path / "binding.sqlite3"))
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
        admitted = await runner.admit_ingress(target, "live")
        assert admitted.created
        await storage.store_native_ref(
            NativeMessageRef(
                id="nref-reaction-outbound",
                event_id="tg-target",
                adapter=TARGET,
                native_channel_id=SAMPLE_CHANNEL,
                native_message_id=REACTION_TARGET_ID,
                native_thread_id=None,
                native_relation_id=None,
                direction="outbound",
                metadata={},
                created_at=datetime.now(timezone.utc),
            )
        )
        enriched = await RelationEnricher(storage).enrich_for_target(
            replace_event(message(), relations=(reaction_relation(None),)),
            target_adapter=TARGET,
            target_channel=SAMPLE_CHANNEL,
        )
        fact = enriched.relations[0].target_fact
    finally:
        await storage.close()
    assert fact is not None and fact.status == "bound"
    assert fact.native_message_id == REACTION_TARGET_ID
    return fact


@pytest.fixture
async def topic_scoped_reaction_fact(tmp_path):
    """Produce the bound fact for a topic-scoped outbound copy by real binding.

    The bot's outbound Telegram copy lives in a forum topic — the bare
    chat in native_channel_id with the thread in native_thread_id — and
    core's relation enricher still binds the reaction relation for the
    bare chat route, the same storage-backed enrichment the delivery
    runner performs before rendering: native_channel_id matches and the
    binding compares no thread.
    """
    from medre.core.engine.pipeline import PipelineConfig, PipelineRunner
    from medre.core.events.bus import EventBus
    from medre.core.events.canonical import (
        CanonicalEvent,
        EventMetadata,
        NativeMessageRef,
    )
    from medre.core.planning import FallbackResolver, RelationResolver
    from medre.core.planning.relation_enricher import RelationEnricher
    from medre.core.routing import Router
    from medre.core.storage.sqlite.storage import SQLiteStorage

    target = CanonicalEvent(
        event_id="tg-target",
        event_kind=EventKind.MESSAGE_CREATED,
        schema_version=1,
        timestamp=datetime.now(timezone.utc),
        source_adapter="matrix_bridge",
        source_transport_id="@river:example.org",
        source_channel_id="!room:example.org",
        parent_event_id=None,
        lineage=(),
        relations=(),
        payload={"text": "Original body"},
        metadata=EventMetadata(),
    )
    storage = SQLiteStorage(str(tmp_path / "binding-topic.sqlite3"))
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
        admitted = await runner.admit_ingress(target, "live")
        assert admitted.created
        await storage.store_native_ref(
            NativeMessageRef(
                id="nref-topic-outbound",
                event_id="tg-target",
                adapter=TARGET,
                native_channel_id=SAMPLE_CHANNEL,
                native_message_id=REACTION_TARGET_ID,
                native_thread_id="7",
                native_relation_id=None,
                direction="outbound",
                metadata={},
                created_at=datetime.now(timezone.utc),
            )
        )
        enriched = await RelationEnricher(storage).enrich_for_target(
            replace_event(message(), relations=(reaction_relation(None),)),
            target_adapter=TARGET,
            target_channel=SAMPLE_CHANNEL,
        )
        fact = enriched.relations[0].target_fact
    finally:
        await storage.close()
    assert fact is not None and fact.status == "bound"
    assert fact.native_message_id == REACTION_TARGET_ID
    return fact


def test_capability_declares_native_reactions_shared_by_fake_and_real():
    assert CAPABILITIES.reactions == "native"


# ---------------------------------------------------------------------------
# Edited identity
# ---------------------------------------------------------------------------


def test_capability_declares_fallback_edits():
    # Telegram users edit natively and the bridge observes the edit, but
    # the adapter cannot rewrite a Telegram message in place, so inbound
    # edits from other transports render as readable text.
    assert CAPABILITIES.edits == "fallback"


def test_edit_event_ids_are_deterministic_per_edit_instance():
    from medre.adapters.telegram.events import edit_event_id

    edited_at = datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone.utc)
    first = edit_event_id(
        "tg-bridge",
        chat_id=SAMPLE_CHANNEL,
        message_id="31",
        edited_at=edited_at,
        text="Corrected text",
    )
    replayed = edit_event_id(
        "tg-bridge",
        chat_id=SAMPLE_CHANNEL,
        message_id="31",
        edited_at=edited_at,
        text="Corrected text",
    )
    assert first == replayed
    digest = hashlib.sha256(b"Corrected text").hexdigest()[:8]
    assert first == (
        f"telegram:tg-bridge:{SAMPLE_CHANNEL}:31:edit:"
        f"{int(edited_at.timestamp())}:{digest}"
    )
    distinct_body = edit_event_id(
        "tg-bridge",
        chat_id=SAMPLE_CHANNEL,
        message_id="31",
        edited_at=edited_at,
        text="Different body",
    )
    assert distinct_body != first
    other_message = edit_event_id(
        "tg-bridge",
        chat_id=SAMPLE_CHANNEL,
        message_id="32",
        edited_at=edited_at,
        text="Corrected text",
    )
    assert other_message != first


def test_edit_event_carries_a_typed_relation_and_no_native_ref():
    from medre.adapters.telegram.events import edit_event

    edited_at = datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone.utc)
    event = edit_event(
        "tg-bridge",
        chat_id=SAMPLE_CHANNEL,
        thread_id=None,
        message_id="31",
        text="Corrected text",
        edited_at=edited_at,
        author_id="21",
        author_name="Example sender",
    )
    assert event.event_kind == EventKind.MESSAGE_EDITED
    # The edit instance mints no native ref of its own: the original
    # message's ID must keep binding uniquely to the original event.
    assert event.source_native_ref is None
    assert event.payload == {"text": "Corrected text"}
    assert len(event.relations) == 1
    relation = event.relations[0]
    assert relation.relation_type == "edit"
    assert relation.target_event_id is None
    assert relation.target_fact is None
    assert relation.target_native_ref == NativeRef("tg-bridge", SAMPLE_CHANNEL, "31")


def test_fake_produces_edit_events_sharing_the_scheme():
    fake = FakeTelegramAdapter("tg-fake")
    event = fake.make_edit_event(target_native_id="44", text="Rewritten body")
    assert event.event_kind == EventKind.MESSAGE_EDITED
    assert event.event_id.startswith(f"telegram:tg-fake:{SAMPLE_CHANNEL}:44:edit:")
    relation = event.relations[0]
    assert relation.relation_type == "edit"
    assert relation.target_native_ref == NativeRef("tg-fake", SAMPLE_CHANNEL, "44")


def test_fake_produces_reaction_events_sharing_the_scheme():
    fake = FakeTelegramAdapter("tg-fake")
    event = fake.make_reaction_event(target_native_id="44", emoji="👍")
    assert event.event_kind == EventKind.MESSAGE_REACTED
    assert event.event_id == f"telegram:tg-fake:{SAMPLE_CHANNEL}:44:reaction:2:👍"
    assert event.source_native_ref is None
    relation = event.relations[0]
    assert relation.relation_type == "reaction"
    assert relation.key == "👍"
    assert relation.target_native_ref == NativeRef("tg-fake", SAMPLE_CHANNEL, "44")


async def test_bound_reaction_represents_the_event_natively(
    renderer, bound_reaction_fact
):
    result = await render(
        renderer, reaction_event(fact=bound_reaction_fact), target_channel=CHANNEL
    )
    assert result.payload == {
        "reaction_native_ref": REACTION_TARGET_ID,
        "reaction_emoji": "👍",
    }
    assert result.fallback_applied is None


async def test_topic_scoped_reaction_fact_keeps_the_inline_description(
    renderer, topic_scoped_reaction_fact
):
    # The outbound copy lives in a forum topic and core still binds its
    # record for the chat-only route — native_channel_id names the bare
    # chat and the binding compares no thread — so the route's own
    # declared scope is what refuses the native render, and the reaction
    # never lands on the topic message.
    fact = topic_scoped_reaction_fact
    assert fact.native_thread_id == "7"
    result = await render(renderer, reaction_event(fact=fact), target_channel=CHANNEL)
    assert "reaction_native_ref" not in result.payload
    assert "reacted 👍" in result.payload["text"]
    assert result.fallback_applied == "relation_reaction"


async def test_strategy_fallback_never_renders_a_native_reaction(
    renderer, bound_reaction_fact
):
    result = await render(
        renderer,
        reaction_event(fact=bound_reaction_fact),
        delivery_strategy="fallback_text",
        target_channel=CHANNEL,
    )
    assert "reaction_native_ref" not in result.payload
    assert "reacted 👍" in result.payload["text"]
    assert result.fallback_applied == "strategy_fallback_text"


@pytest.mark.parametrize(
    "fact",
    [OUT_OF_SCOPE_FACT, None, WRONG_ADAPTER_FACT, WRONG_CHAT_FACT, MALFORMED_ID_FACT],
)
async def test_unresolved_reaction_keeps_the_inline_description(renderer, fact):
    result = await render(
        renderer, reaction_event((reaction_relation(fact),)), target_channel=CHANNEL
    )
    assert "reaction_native_ref" not in result.payload
    assert "reacted 👍" in result.payload["text"]
    assert result.fallback_applied == "relation_reaction"


async def test_reaction_needs_to_be_the_event_only_relation(
    renderer, bound_reaction_fact
):
    paired = reaction_event(
        (
            reaction_relation(bound_reaction_fact),
            reaction_relation(bound_reaction_fact, key="🔥"),
        )
    )
    result = await render(renderer, paired, target_channel=CHANNEL)
    assert "reaction_native_ref" not in result.payload
    assert "reacted 👍" in result.payload["text"]
    threaded = reaction_event(
        (
            reaction_relation(bound_reaction_fact),
            EventRelation(
                relation_type="thread",
                target_event_id="earlier",
                target_native_ref=None,
                key=None,
                fallback_text="Earlier topic",
            ),
        )
    )
    result = await render(renderer, threaded, target_channel=CHANNEL)
    assert "reaction_native_ref" not in result.payload


async def test_only_reaction_events_render_a_native_reaction(
    renderer, bound_reaction_fact
):
    # An authored message that merely carries a reaction relation keeps its
    # body: a native reaction artifact cannot carry the text too.
    event = replace_event(
        message(),
        relations=(reaction_relation(bound_reaction_fact),),
    )
    result = await render(renderer, event, target_channel=CHANNEL)
    assert "reaction_native_ref" not in result.payload
    assert "Hello from Matrix" in result.payload["text"]


async def test_control_character_reaction_key_degrades_inline(
    renderer, bound_reaction_fact
):
    result = await render(
        renderer,
        reaction_event((reaction_relation(bound_reaction_fact, key="👍\x07"),)),
        target_channel=CHANNEL,
    )
    assert "reaction_native_ref" not in result.payload
    assert "reacted" in result.payload["text"]


@pytest.mark.parametrize("key", ["+1", "like", "thumbs up"])
async def test_obvious_non_emoji_reaction_keys_degrade_inline(
    renderer, bound_reaction_fact, key
):
    # An all-ASCII key is prose, not an emoji: no reaction emoji carries
    # one, so the key keeps the inline description instead of becoming a
    # wire-refused native reaction.
    result = await render(
        renderer,
        reaction_event((reaction_relation(bound_reaction_fact, key=key),)),
        target_channel=CHANNEL,
    )
    assert "reaction_native_ref" not in result.payload
    assert f"reacted {key}" in result.payload["text"]
    assert result.fallback_applied == "relation_reaction"


async def test_fake_produced_ids_round_trip_as_native_reply_targets(renderer):
    fake = await started_fake()
    try:
        seeded = await fake.deliver(
            RenderingResult("src", "tg-fake", SAMPLE_CHANNEL, {"text": "seed"})
        )
        produced = seeded.native_message_id
        assert produced.isascii() and produced.isdigit() and int(produced) > 0
        event = fake.make_event(
            text="hello", event_kind="message.text", reply_to_native_id=produced
        )
        assert event.relations[0].target_native_ref == NativeRef(
            "tg-fake", SAMPLE_CHANNEL, produced
        )
        relation = EventRelation(
            relation_type="reply",
            target_event_id="tg-target",
            target_native_ref=NativeRef(TARGET, SAMPLE_CHANNEL, produced),
            key=None,
            fallback_text="Earlier topic",
            metadata={},
            target_fact=RelationTargetFact(
                status="bound",
                adapter=TARGET,
                native_channel_id=SAMPLE_CHANNEL,
                native_message_id=produced,
                direction="outbound",
            ),
        )
        result = await render(
            renderer,
            replace_event(message(), relations=(relation,)),
            target_channel=CHANNEL,
        )
        assert result.payload["reply_native_ref"] == produced
        replayed = await fake.deliver(
            RenderingResult("src", "tg-fake", SAMPLE_CHANNEL, result.payload)
        )
        assert replayed.native_message_id.isdigit()
    finally:
        await fake.stop()


# ---------------------------------------------------------------------------
# Attachment payloads
# ---------------------------------------------------------------------------


def file_event(payload, *, relations=()):
    return CanonicalEvent(
        event_id="file-evt",
        event_kind=EventKind.MESSAGE_FILE,
        schema_version=1,
        timestamp=datetime.now(timezone.utc),
        source_adapter="source",
        source_transport_id="matrix",
        source_channel_id="!room:example.org",
        parent_event_id=None,
        lineage=(),
        relations=relations,
        payload=payload,
        metadata=EventMetadata(
            native=NativeMetadata(data={"matrix": {"sender": "@sam:example.org"}})
        ),
    )


def retained_descriptor_payload(**overrides):
    descriptor = {
        "kind": "file",
        "filename": "notes.txt",
        "mime_type": "text/plain",
        "size_bytes": 12345,
        "content_ref": "sha256:" + "a" * 64,
    }
    descriptor.update(overrides)
    return descriptor


async def test_retained_file_renders_the_attachment_payload(renderer):
    event = file_event({"text": "the doc", "attachment": retained_descriptor_payload()})
    result = await render(
        renderer,
        event,
        max_text_chars=TELEGRAM_TEXT_CHARS,
    )
    assert result.payload["attachment"] == retained_descriptor_payload()
    assert result.payload["text"] == "[MA] River: the doc"
    assert result.metadata["attachment_state"] == "retained"


async def test_retained_captionless_file_still_carries_the_prefix(renderer):
    event = file_event({"text": "", "attachment": retained_descriptor_payload()})
    result = await render(
        renderer,
        event,
        max_text_chars=TELEGRAM_TEXT_CHARS,
    )
    # A retained file is content even without a caption, so the sender
    # attribution rides the media caption instead of being skipped.
    assert result.payload["attachment"] == retained_descriptor_payload()
    assert result.payload["text"] == "[MA] River: "
    assert result.metadata["relay_prefix_rendered"] == "[MA] River: "
    assert result.metadata["attachment_state"] == "retained"


@pytest.mark.parametrize(
    ("max_text_chars", "max_text_bytes"),
    [(len("[MA] River: ") - 1, len("[MA] River: "))],
)
async def test_cut_prefix_leaves_no_room_for_a_captionless_retained_file(
    renderer, max_text_chars, max_text_bytes
):
    event = file_event({"text": "", "attachment": retained_descriptor_payload()})
    with pytest.raises(ValueError, match="no room"):
        await render(
            renderer,
            event,
            max_text_chars=max_text_chars,
            max_text_bytes=max_text_bytes,
        )


async def test_exact_prefix_budget_still_renders_a_captionless_retained_file(
    renderer,
):
    event = file_event({"text": "", "attachment": retained_descriptor_payload()})
    result = await render(renderer, event, max_text_chars=len("[MA] River: "))
    assert result.payload["text"] == "[MA] River: "
    assert result.metadata["attachment_state"] == "retained"


async def test_empty_prefix_leaves_a_captionless_retained_file_untouched(renderer):
    renderer._configs[TARGET] = replace(renderer._configs[TARGET], relay_prefix="")
    event = file_event({"text": "", "attachment": retained_descriptor_payload()})
    result = await render(
        renderer,
        event,
        max_text_chars=TELEGRAM_TEXT_CHARS,
    )
    # An explicitly empty relay_prefix is the attribution opt-out, also
    # for a captionless retained file.
    assert result.payload["attachment"] == retained_descriptor_payload()
    assert result.payload["text"] == ""
    assert not any(key.startswith("relay_prefix_") for key in result.metadata)


async def test_unavailable_file_renders_the_readable_description(renderer):
    event = file_event(
        {
            "text": "look",
            "attachment": {
                "kind": "file",
                "filename": "notes.txt",
                "size_bytes": 12345,
                "unavailable_reason": "oversized",
            },
        }
    )
    result = await render(
        renderer,
        event,
        max_text_chars=TELEGRAM_TEXT_CHARS,
    )
    assert "attachment" not in result.payload
    assert result.payload["text"] == (
        "[MA] River: [file: notes.txt, 12345 bytes; unavailable]\nlook"
    )
    assert result.metadata["attachment_state"] == "unavailable"


async def test_caption_budget_is_the_telegram_caption_limit(renderer):
    event = file_event(
        {"text": "x" * 2_000, "attachment": retained_descriptor_payload()}
    )
    result = await render(
        renderer,
        event,
        max_text_chars=TELEGRAM_TEXT_CHARS,
    )
    assert len(result.payload["text"]) == 1_024
    assert result.truncated is True


async def test_unavailable_caption_keeps_the_text_budget(renderer):
    event = file_event(
        {
            "text": "x" * 2_000,
            "attachment": {
                "kind": "file",
                "filename": "notes.txt",
                "size_bytes": 12345,
                "unavailable_reason": "oversized",
            },
        }
    )
    result = await render(
        renderer,
        event,
        max_text_chars=TELEGRAM_TEXT_CHARS,
    )
    # An unavailable descriptor renders as plain text, so the caption
    # bound must not truncate it to the 1024-character media caption limit.
    assert "attachment" not in result.payload
    assert len(result.payload["text"]) > 1_024
    assert result.truncated is False


async def test_file_reply_renders_the_native_reply_pair(renderer):
    relation = reply_relation(replace_event(BOUND_FACT, native_thread_id=None))
    event = file_event(
        {"text": "the doc", "attachment": retained_descriptor_payload()},
        relations=(relation,),
    )
    ctx = {"delivery_strategy": "direct", "target_channel": CHANNEL}
    result = await render(
        renderer,
        event,
        max_text_chars=TELEGRAM_TEXT_CHARS,
        **ctx,
    )
    assert result.payload["reply_native_ref"] == REPLY_ID
    assert result.payload["attachment"] == retained_descriptor_payload()
