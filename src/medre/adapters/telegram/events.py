"""Telegram message identity and SDK-free canonical event mapping."""

from collections.abc import Mapping
from datetime import datetime
from hashlib import sha256

from medre.adapters.metadata import current_namespace, versioned_namespace
from medre.core.events.canonical import CanonicalEvent, EventRelation, NativeRef
from medre.core.events.kinds import EventKind
from medre.core.events.metadata import EventMetadata, NativeMetadata

from .config import SAMPLE_CHANNEL


def namespace(data: Mapping[str, object]) -> Mapping[str, object]:
    return current_namespace(data, "telegram", 1)


def versioned(data: Mapping[str, object]) -> Mapping[str, object]:
    return versioned_namespace(data, "telegram")


def attribution(
    data: dict[str, object], *, source_transport_id: str | None = None
) -> dict[str, str | None]:
    sender = namespace(data).get("author_id")
    label = namespace(data).get("author_name")
    return {
        "source_sender_id": sender if isinstance(sender, str) else None,
        "source_sender_label": label if isinstance(label, str) else None,
    }


def message_event(
    adapter_id: str,
    *,
    chat_id: str,
    thread_id: str | None,
    message_id: str,
    text: str,
    timestamp: datetime,
    author_id: str,
    author_name: str,
    reply: NativeRef | None = None,
) -> CanonicalEvent:
    address = chat_id if thread_id is None else f"{chat_id}/{thread_id}"
    relations: tuple[EventRelation, ...] = ()
    if reply is not None:
        relations = (
            EventRelation(
                relation_type="reply",
                target_event_id=None,
                target_native_ref=reply,
                key=None,
                fallback_text=None,
            ),
        )
    return CanonicalEvent(
        event_id=f"telegram:{adapter_id}:{chat_id}:{message_id}",
        event_kind=EventKind.MESSAGE_TEXT,
        schema_version=1,
        timestamp=timestamp,
        source_adapter=adapter_id,
        source_transport_id="telegram",
        source_channel_id=address,
        parent_event_id=None,
        lineage=(),
        relations=relations,
        payload={"text": text},
        metadata=EventMetadata(
            native=NativeMetadata(
                data={
                    "telegram": {
                        "schema_version": 1,
                        "author_id": author_id,
                        "author_name": author_name,
                    }
                }
            )
        ),
        source_native_ref=NativeRef(adapter_id, chat_id, message_id, thread_id),
    )


def edit_event_id(
    adapter_id: str,
    *,
    chat_id: str,
    message_id: str,
    edited_at: datetime,
    text: str,
) -> str:
    """Name one edit instance in the chat-scoped message namespace.

    Telegram reuses the message ID for every edit and supplies no edit
    identity of its own, so the scheme derives one: the message-scoped base
    ID, the edit epoch second, and a short content hash of the edited body.
    The same edit redelivered maps to the same canonical ID; distinct bodies
    edited within the same second stay distinct, and identical content in
    the same second is the same edit fact and dedupes.
    """
    epoch = int(edited_at.timestamp())
    digest = sha256(text.encode("utf-8")).hexdigest()[:8]
    return f"telegram:{adapter_id}:{chat_id}:{message_id}:edit:{epoch}:{digest}"


def edit_event(
    adapter_id: str,
    *,
    chat_id: str,
    thread_id: str | None,
    message_id: str,
    text: str,
    edited_at: datetime,
    author_id: str,
    author_name: str,
) -> CanonicalEvent:
    """Build the canonical edit event for one edited Telegram message.

    The event references the original message through its native ref and
    mints no native ref of its own: the original message's ID must keep
    binding uniquely to the original canonical event, and nothing in the
    Bot API can address an edit instance natively.
    """
    address = chat_id if thread_id is None else f"{chat_id}/{thread_id}"
    return CanonicalEvent(
        event_id=edit_event_id(
            adapter_id,
            chat_id=chat_id,
            message_id=message_id,
            edited_at=edited_at,
            text=text,
        ),
        event_kind=EventKind.MESSAGE_EDITED,
        schema_version=1,
        timestamp=edited_at,
        source_adapter=adapter_id,
        source_transport_id="telegram",
        source_channel_id=address,
        parent_event_id=None,
        lineage=(),
        relations=(
            EventRelation(
                relation_type="edit",
                target_event_id=None,
                target_native_ref=NativeRef(adapter_id, chat_id, message_id),
                key=None,
                fallback_text=None,
            ),
        ),
        payload={"text": text},
        metadata=EventMetadata(
            native=NativeMetadata(
                data={
                    "telegram": {
                        "schema_version": 1,
                        "author_id": author_id,
                        "author_name": author_name,
                        "edit_epoch_seconds": int(edited_at.timestamp()),
                    }
                }
            )
        ),
        source_native_ref=None,
    )


def reaction_event_id(
    adapter_id: str,
    *,
    chat_id: str,
    message_id: str,
    actor_id: str,
    emoji: str,
) -> str:
    """Name one reaction fact: who reacted with what to which message.

    Telegram assigns no identity to a reaction, so the scheme derives one
    from the reaction fact itself. The same update redelivered maps to the
    same canonical ID, and a removed-then-repeated reaction maps to the
    fact it re-asserts.
    """
    return f"telegram:{adapter_id}:{chat_id}:{message_id}:reaction:{actor_id}:{emoji}"


def reaction_event(
    adapter_id: str,
    *,
    chat_id: str,
    message_id: str,
    emoji: str,
    timestamp: datetime,
    actor_id: str,
    actor_name: str,
) -> CanonicalEvent:
    """Build the canonical reaction event for one emoji reaction fact.

    The reacted message is referenced through its native ref, and the event
    mints no native ref of its own: the message's ID must keep binding
    uniquely to the message event, and nothing in the Bot API can address a
    reaction instance. A reaction carries no body text; the exact canonical
    key is the reaction's whole content.
    """
    return CanonicalEvent(
        event_id=reaction_event_id(
            adapter_id,
            chat_id=chat_id,
            message_id=message_id,
            actor_id=actor_id,
            emoji=emoji,
        ),
        event_kind=EventKind.MESSAGE_REACTED,
        schema_version=1,
        timestamp=timestamp,
        source_adapter=adapter_id,
        source_transport_id="telegram",
        source_channel_id=chat_id,
        parent_event_id=None,
        lineage=(),
        relations=(
            EventRelation(
                relation_type="reaction",
                target_event_id=None,
                target_native_ref=NativeRef(adapter_id, chat_id, message_id),
                key=emoji,
                fallback_text=None,
            ),
        ),
        payload={"text": ""},
        metadata=EventMetadata(
            native=NativeMetadata(
                data={
                    "telegram": {
                        "schema_version": 1,
                        "author_id": actor_id,
                        "author_name": actor_name,
                    }
                }
            )
        ),
        source_native_ref=None,
    )


def fake_event(
    adapter_id: str,
    text: str,
    timestamp: datetime,
    reply: NativeRef | None = None,
    *,
    message_id: str,
) -> CanonicalEvent:
    """Build one fake ingress event with the adapter-supplied message ID.

    The caller's allocator owns the ID: unique positive decimal strings so
    that reply relations seeded from a fake-produced ID pass every decimal
    native-ID gate between the fake, the renderer, and core.
    """
    return message_event(
        adapter_id,
        chat_id=SAMPLE_CHANNEL,
        thread_id=None,
        message_id=message_id,
        text=text,
        timestamp=timestamp,
        author_id="2",
        author_name="Example sender",
        reply=reply,
    )
