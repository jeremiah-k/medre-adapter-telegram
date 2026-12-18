"""Telegram message identity and SDK-free canonical event mapping."""

from collections.abc import Mapping
from datetime import datetime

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
