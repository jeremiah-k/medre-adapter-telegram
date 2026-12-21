"""Telegram renderer for target-specific event rendering.

The :class:`TelegramRenderer` converts canonical events into
Telegram-ready content payloads (``{"text": ...}`` for one chat/topic
message).

The renderer is initialised with a mapping of adapter IDs to
:class:`~medre.adapters.telegram.config.TelegramConfig` instances. At
render time the config for *target_adapter* is resolved from this
mapping — an unknown target raises :class:`KeyError`.

**Cross-transport sender attribution.** With the default (unset)
``relay_prefix`` the renderer composes the shared attribution prefix
from projected source data: foreign sources render
``[{origin_code}] {sender}/{origin_label}: `` — e.g. ``[MA]
River/MatrixRoom: `` — with the ``/{origin_label}`` segment omitted
when no origin label resolved. The origin code names the ORIGIN
transport (``MA`` Matrix, ``BC`` bitchat, ``TG`` Telegram, ``DS``
Discord, ``MC`` MeshCore, ``MT`` Meshtastic, ``LX`` LXMF, ``XM`` XMPP,
``SC`` SimpleX, ``CM`` Chatmail). Same-transport sources and sources
with no projected platform render the untagged ``{sender}: ``. An
explicitly empty ``relay_prefix`` disables attribution entirely; any
other string is a strict custom template. Retained attachments carry
the prefix on the media caption, so even a captionless file stays
attributed; an unavailable descriptor renders the readable
description as text and takes the prefix the same way.

Telegram bounds one message to 4096 characters, and the adapter's
delivery gate refuses longer bodies. The renderer therefore truncates
prefix plus text within the effective character budget (the smaller of
the rendering context budget and the Telegram bound) instead of cutting
only the body — the prefix always counts against the budget.
Truncation is reported in rendering metadata, never hidden.

**Native replies.** A destination-bound reply relation renders as a native
Telegram reply: the payload carries ``reply_native_ref`` plus a
budget-checked ``reply_fallback_text`` pair, and the reply prose is not
duplicated inline. The composed degraded re-send shares the body's budget:
the empty fallback wrapper is reserved before the body is truncated and the
quote is cut to whatever budget remains. Binding resolves through core
``destination_native_message_id`` with ``require_fact=True`` — raw native
references never drive sends — scoped to the route's exact declared topic
scope: the chat-only address declares thread None, the topic address
declares its thread, and a bound fact carrying another scope never
renders natively. Unbound, wrong-scope, or non-direct deliveries keep the
readable inline ``[replying to: …]`` fallback with
``fallback_applied="relation_reply"``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Mapping, cast

from medre.adapters.metadata import project_source_fields
from medre.core.events import CanonicalEvent, EventKind
from medre.core.events.attachments import (
    AttachmentDescriptor,
    attachment_descriptor_from_event_payload,
)
from medre.core.rendering.attribution import (
    TRUNCATABLE_RELAY_LABELS,
    format_checked_relay_prefix,
    format_default_relay_prefix,
    resolve_relay_attribution,
)
from medre.core.rendering.relations import (
    destination_native_message_id,
    reaction_key,
    relation_target_display,
)
from medre.core.rendering.renderer import (
    FallbackApplied,
    RenderingContext,
    RenderingResult,
)
from medre.core.rendering.text import TextRenderer
from medre.core.rendering.text_helpers import (
    extract_event_text,
    truncate_text,
    truncate_text_bytes,
)
from msgspec.structs import replace as replace_event

from .config import (
    CAPTION_CHARS_LIMIT,
    REPLY_FALLBACK_TEMPLATE,
    parse_address,
    parse_message_id,
    parse_reaction_emoji,
)

if TYPE_CHECKING:
    from medre.core.events import EventRelation

    from .config import TelegramConfig

_TEXT_RENDERER = TextRenderer()

# One Telegram message carries at most 4096 characters. The adapter's
# capability declaration (``CAPABILITIES.max_text_chars``) and delivery
# gate enforce the same bound.
TEXT_CHARS_LIMIT = 4_096


def _attachment_description(descriptor: AttachmentDescriptor) -> str:
    """Compose the deterministic readable line for unretained content.

    Content is never fabricated: an unavailable descriptor describes the
    attachment honestly — kind, filename when the source declared one,
    and the source-declared size — and carries no usable content.
    """
    head = (
        descriptor.kind
        if descriptor.filename is None
        else f"{descriptor.kind}: {descriptor.filename}"
    )
    size = "" if descriptor.size_bytes is None else f", {descriptor.size_bytes} bytes"
    return f"[{head}{size}; unavailable]"


def _fact_matches_route_scope(relation: EventRelation, topic: int | None) -> bool:
    """Whether the bound fact carries the route's exact declared topic scope.

    A chat-only address declares thread None and a topic address declares
    its thread, so a native target must carry that same scope: a target
    bound in another scope — a topic-scoped copy against a chat-only
    route, or a chat-only copy against a topic route — refuses the native
    render and keeps the readable inline fallback.
    """
    fact = relation.target_fact
    declared = str(topic) if topic is not None else None
    return fact is not None and fact.native_thread_id == declared


def _bound_reply(
    event: CanonicalEvent, ctx: RenderingContext
) -> tuple[EventRelation, str] | None:
    """Resolve the one destination-bound reply relation and its native ID."""
    if ctx.delivery_strategy != "direct" or not ctx.target_channel:
        return None
    replies = [rel for rel in event.relations if rel.relation_type == "reply"]
    if len(replies) != 1:
        return None
    relation = replies[0]
    try:
        chat, topic = parse_address(ctx.target_channel)
    except ValueError:
        return None
    if not _fact_matches_route_scope(relation, topic):
        return None
    native_message_id = destination_native_message_id(
        relation, ctx.target_adapter, str(chat), require_fact=True
    )
    if native_message_id is None:
        return None
    try:
        parse_message_id(native_message_id)
    except ValueError:
        return None
    return relation, native_message_id


def _bound_reaction(
    event: CanonicalEvent, ctx: RenderingContext
) -> tuple[EventRelation, str, str] | None:
    """Resolve the one destination-bound reaction relation for native delivery.

    Only a pure reaction event renders as one native reaction artifact: a
    canonical reaction carries no body text, so a second relation or authored
    content would be silently dropped by the artifact-only payload and keeps
    the readable inline description instead.
    """
    if (
        ctx.delivery_strategy != "direct"
        or not ctx.target_channel
        or event.event_kind != EventKind.MESSAGE_REACTED
        or len(event.relations) != 1
        or event.relations[0].relation_type != "reaction"
    ):
        return None
    relation = event.relations[0]
    try:
        chat, topic = parse_address(ctx.target_channel)
    except ValueError:
        return None
    if not _fact_matches_route_scope(relation, topic):
        return None
    native_message_id = destination_native_message_id(
        relation, ctx.target_adapter, str(chat), require_fact=True
    )
    if native_message_id is None:
        return None
    try:
        parse_message_id(native_message_id)
        emoji = parse_reaction_emoji(reaction_key(relation))
    except ValueError:
        return None
    return relation, native_message_id, emoji


class TelegramRenderer:
    """Renderer for Telegram chat and forum-topic targets.

    Produces content dicts with ``text`` for one chat/topic message.
    """

    name: str = "telegram"
    """Platform name this renderer handles (used by the rendering pipeline
    when a platform registry is available)."""

    _PLATFORM: str = "telegram"

    def __init__(
        self,
        *,
        configs: Mapping[str, "TelegramConfig"],
        source_attribution: dict[str, Any] | None = None,
    ) -> None:
        if not configs:
            raise ValueError(
                "TelegramRenderer requires at least one adapter config. "
                "Pass a non-empty configs mapping."
            )
        self._configs: dict[str, TelegramConfig] = dict(configs)
        self._source_attribution: dict[str, Any] = dict(source_attribution or {})

    def can_render(self, event: CanonicalEvent, ctx: RenderingContext) -> bool:
        """Return ``True`` for Telegram targets with a registered config."""
        return (
            ctx.target_platform == self._PLATFORM
            and ctx.target_adapter in self._configs
            and (
                _TEXT_RENDERER.can_render(event, ctx)
                or event.event_kind == EventKind.MESSAGE_FILE
            )
        )

    async def render(
        self,
        event: CanonicalEvent,
        ctx: RenderingContext,
    ) -> RenderingResult:
        """Render a canonical event into a Telegram content payload."""
        target_adapter = ctx.target_adapter
        try:
            adapter_config = self._configs[target_adapter]
        except KeyError:
            raise KeyError(
                f"No TelegramConfig registered for target_adapter "
                f"{target_adapter!r}. Known adapters: "
                f"{sorted(self._configs.keys())}"
            ) from None

        reaction_binding = _bound_reaction(event, ctx)
        if reaction_binding is not None:
            _, reaction_native_id, reaction_emoji = reaction_binding
            return RenderingResult(
                event_id=event.event_id,
                target_adapter=target_adapter,
                target_channel=ctx.target_channel,
                payload={
                    "reaction_native_ref": reaction_native_id,
                    "reaction_emoji": reaction_emoji,
                },
                metadata={"renderer": self.name},
                truncated=False,
                fallback_applied=None,
            )

        reply_binding = _bound_reply(event, ctx)
        if reply_binding is not None:
            reply_relation, reply_native_id = reply_binding
            # Core's extract_event_text carries the kind-specific text (for
            # example a presence description); the natively represented reply
            # is lifted out so only the remaining relations degrade inline.
            text = extract_event_text(
                replace_event(
                    event,
                    relations=tuple(
                        rel for rel in event.relations if rel is not reply_relation
                    ),
                )
            )
        else:
            reply_relation = None
            reply_native_id = None
            text = extract_event_text(event)
        is_fallback = ctx.delivery_strategy == "fallback_text"

        # A message.file event carries its attachment descriptor in the
        # canonical payload. Retained content rides the payload to the
        # adapter's delivery seam; unretained content renders as the
        # honest readable description plus any caption instead.
        file_descriptor = (
            attachment_descriptor_from_event_payload(event.payload)
            if event.event_kind == EventKind.MESSAGE_FILE
            else None
        )
        attachment_state: str | None = None
        if file_descriptor is not None:
            attachment_state = "retained" if file_descriptor.retained else "unavailable"
            if not file_descriptor.retained:
                description = _attachment_description(file_descriptor)
                text = f"{description}\n{text}" if text else description

        prefix_template = adapter_config.relay_prefix
        has_body = bool(text)
        # A retained attachment is content even without a caption: the
        # media call still delivers it, so the attribution prefix rides
        # the caption and the source sender stays identifiable. An
        # explicitly empty relay_prefix remains the opt-out.
        apply_prefix = prefix_template != "" and (
            bool(text.strip()) or attachment_state == "retained"
        )
        resolved_prefix_template = ""
        rendered_prefix = ""
        prefix_formatting_error: str | None = None
        prefix_vars_used: tuple[str, ...] = ()
        prefix_vars_missing: tuple[str, ...] = ()
        prefix_vars_unknown: tuple[str, ...] = ()

        if apply_prefix:
            src_attr_cfg = self._source_attribution.get(event.source_adapter)
            native_data: dict[str, object] = {}
            if event.metadata and event.metadata.native:
                native_data = dict(event.metadata.native.data)

            platform_hint = (
                getattr(src_attr_cfg, "platform", None) if src_attr_cfg else None
            )
            projected = project_source_fields(
                native_data,
                source_adapter=event.source_adapter,
                source_transport_id=event.source_transport_id,
                platform_hint=platform_hint,
            )

            attr = resolve_relay_attribution(
                event,
                source_origin_label=ctx.source_origin_label,
                configured_origin_label=getattr(src_attr_cfg, "origin_label", None),
                source_attribution=ctx.source_attribution,
                projected_fields=projected,
            )
            if prefix_template is None:
                prefix_result = format_default_relay_prefix(
                    attr, target_platform=self._PLATFORM
                )
            else:
                prefix_result = format_checked_relay_prefix(
                    prefix_template, attr, truncatable=TRUNCATABLE_RELAY_LABELS
                )
            resolved_prefix_template = prefix_result.template_used
            rendered_prefix = prefix_result.rendered_prefix
            prefix_formatting_error = prefix_result.formatting_error
            prefix_vars_used = prefix_result.variables_used
            prefix_vars_missing = prefix_result.missing_variables
            prefix_vars_unknown = prefix_result.unknown_variables
            if prefix_formatting_error:
                raise ValueError(f"Invalid relay_prefix: {prefix_formatting_error}")
            text = rendered_prefix + text

        # A retained attachment carries its caption on the media call,
        # which enforces the tighter Bot API caption bound (1024
        # characters, tighter than the 4096-character message budget);
        # an unavailable descriptor renders as plain text and keeps the
        # full message budget.
        char_bound = (
            CAPTION_CHARS_LIMIT if attachment_state == "retained" else TEXT_CHARS_LIMIT
        )
        selected_max_text_chars = (
            ctx.max_text_chars if ctx.max_text_chars is not None else char_bound
        )
        max_text_chars = max(0, min(selected_max_text_chars, char_bound))

        original_length = len(text)
        if reply_binding is not None:
            # The delivery gate composes the degraded re-send as
            # REPLY_FALLBACK_TEMPLATE.format(quote=..., text=...), so the
            # empty wrapper is reserved from the character and UTF-8 byte
            # budgets before the body is truncated and the quote receives
            # whatever remains in both budgets, cut on character boundaries.
            wrapper = REPLY_FALLBACK_TEMPLATE.format(quote="", text="")
            wrapper_chars = len(wrapper)
            wrapper_bytes = len(wrapper.encode("utf-8"))
            if max_text_chars < wrapper_chars or (
                ctx.max_text_bytes is not None and ctx.max_text_bytes < wrapper_bytes
            ):
                # The degraded re-send for a refused reply target carries
                # the fixed wrapper alone; a budget smaller than that can
                # never deliver the bound reply in budget, so the payload
                # is rejected instead of emitting a caption that grows
                # past the budget on degradation.
                raise ValueError(
                    "Telegram text budget leaves no room for the reply "
                    "fallback wrapper"
                )
            body_char_budget = max_text_chars - wrapper_chars
            body_byte_budget = (
                None
                if ctx.max_text_bytes is None
                else ctx.max_text_bytes - wrapper_bytes
            )
        else:
            body_char_budget = max_text_chars
            body_byte_budget = ctx.max_text_bytes
        text, truncated_chars = truncate_text(text, max_text_chars=body_char_budget)
        text, truncated_bytes, _, _ = truncate_text_bytes(text, body_byte_budget)
        was_truncated = truncated_chars or truncated_bytes
        if (has_body and len(text) <= len(rendered_prefix)) or (
            apply_prefix and len(text) < len(rendered_prefix)
        ):
            raise ValueError("Telegram text budget leaves no room for the message body")

        content: dict[str, object] = {"text": text}
        if attachment_state == "retained":
            content["attachment"] = file_descriptor.to_payload()
        metadata: dict[str, object] = {
            "renderer": self.name,
            "original_length": original_length,
            "rendered_length": len(text),
            "max_text_chars": max_text_chars,
            "truncated": was_truncated,
        }
        if attachment_state is not None:
            metadata["attachment_state"] = attachment_state
        if reply_binding is not None:
            fallback_quote = " ".join(relation_target_display(reply_relation).split())
            quote_char_budget = max(0, max_text_chars - len(text) - wrapper_chars)
            fallback_quote, quote_truncated = truncate_text(
                fallback_quote, max_text_chars=quote_char_budget
            )
            if ctx.max_text_bytes is None:
                quote_byte_truncated = False
            else:
                quote_byte_budget = max(
                    0,
                    ctx.max_text_bytes - len(text.encode("utf-8")) - wrapper_bytes,
                )
                fallback_quote, quote_byte_truncated, _, _ = truncate_text_bytes(
                    fallback_quote, quote_byte_budget
                )
            metadata["reply_fallback_truncated"] = bool(
                was_truncated or quote_truncated or quote_byte_truncated
            )
            content["reply_native_ref"] = reply_native_id
            content["reply_fallback_text"] = fallback_quote

        represented = () if reply_relation is None else (reply_relation,)
        relation = next(
            (rel for rel in event.relations if rel not in represented), None
        )
        fallback_applied: FallbackApplied | None = None
        if is_fallback:
            fallback_applied = "strategy_fallback_text"
            if relation is not None:
                metadata["strategy_relation_type"] = relation.relation_type
        elif relation is not None:
            # FallbackApplied has one relation_ label per canonical relation type.
            fallback_applied = cast(
                FallbackApplied, f"relation_{relation.relation_type}"
            )

        if resolved_prefix_template:
            metadata["relay_prefix_template"] = resolved_prefix_template
            metadata["relay_prefix_rendered"] = rendered_prefix
            metadata["relay_prefix_variables_used"] = prefix_vars_used
            metadata["relay_prefix_missing_variables"] = prefix_vars_missing
            metadata["relay_prefix_unknown_variables"] = prefix_vars_unknown
            metadata["relay_prefix_formatting_error"] = prefix_formatting_error

        return RenderingResult(
            event_id=event.event_id,
            target_adapter=target_adapter,
            target_channel=ctx.target_channel,
            payload=content,
            metadata=metadata,
            truncated=was_truncated,
            fallback_applied=fallback_applied,
        )


def build_telegram_renderer(
    *,
    runtime_configs: Mapping[str, Any],
    all_runtime_configs: Mapping[str, Mapping[str, Any]],
    source_attribution: Mapping[str, Any],
) -> TelegramRenderer | None:
    """Build the registered Telegram renderer for runtime assembly."""
    del all_runtime_configs
    configs: dict[str, TelegramConfig] = {}
    for rtc in runtime_configs.values():
        if not getattr(rtc, "enabled", False):
            continue
        config = rtc.config
        if config is None:
            continue
        configs[rtc.adapter_id] = config
    if not configs:
        return None
    return TelegramRenderer(
        configs=configs,
        source_attribution=dict(source_attribution),
    )
