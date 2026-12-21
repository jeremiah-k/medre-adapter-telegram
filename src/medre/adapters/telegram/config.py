"""SDK-free configuration and addressing for Telegram chats and forum topics."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Self, cast

from medre.config.model import GenericAdapterRuntimeConfig
from medre.core.rendering.attribution import (
    TRUNCATABLE_RELAY_LABELS,
    validate_relay_prefix,
)

SAMPLE_CHANNEL = "-1001234567890"
_MESSAGE_ID = re.compile(r"[1-9][0-9]{0,18}")

# One Bot API consumer per token: shared operator guidance for the runtime
# poller and the SDK-free address command.
CONFLICT = (
    "Telegram polling requires one consumer per bot token and no configured webhook"
)

# The one inline reply shape shared by the renderer's quote budget and the
# degraded re-send: reserving the wrapper length keeps a budgeted fallback
# plus body within the character cap by construction.
REPLY_FALLBACK_TEMPLATE = "[replying to: {quote}] {text}"

# One Bot API media caption carries at most 1024 characters; the renderer
# budgets prefix plus caption against this bound and the delivery gate
# refuses anything longer instead of truncating silently.
CAPTION_CHARS_LIMIT = 1_024


def parse_message_id(value: object) -> int:
    """Read one canonical positive Telegram message ID string."""
    if not isinstance(value, str) or _MESSAGE_ID.fullmatch(value) is None:
        raise ValueError("expected a positive decimal Telegram message ID")
    message_id = int(value)
    if message_id >= 2**63:
        raise ValueError("Telegram message ID is out of range")
    return message_id


_REACTION_EMOJI_MAX_CHARS = 64


def parse_reaction_emoji(value: object) -> str:
    """Read one canonical reaction key: a bounded emoji string.

    Telegram's active reaction list is dynamic, so membership is the wire's
    decision; this gate only refuses keys that no transport can represent —
    empty, oversized, carrying control, surrogate, or separator characters,
    or holding no non-ASCII character at all, which no reaction emoji does.
    Format characters such as zero-width joiners stay valid so composed
    emoji sequences survive intact.
    """
    if (
        not isinstance(value, str)
        or not value
        or len(value) > _REACTION_EMOJI_MAX_CHARS
    ):
        raise ValueError("expected a bounded nonempty reaction key")
    if any(unicodedata.category(char) in {"Cc", "Cs", "Zl", "Zp"} for char in value):
        raise ValueError("reaction key must not carry control or separator characters")
    if value.isascii():
        # Every reaction emoji, keycap sequence included, carries a non-ASCII
        # code point; an all-ASCII key such as "+1" is prose, not an emoji.
        raise ValueError("reaction key must contain an emoji character")
    return value


def parse_address(value: object) -> tuple[int, int | None]:
    """Read a chat ID or a chat/topic pair in canonical decimal form."""
    if not isinstance(value, str):
        raise ValueError("expected a quoted Telegram chat ID or chat/topic")
    match = re.fullmatch(r"(-?[1-9][0-9]{0,15})(?:/([1-9][0-9]{0,9}))?", value)
    if match is None:
        raise ValueError("expected a quoted Telegram chat ID or chat/topic")
    chat = int(match[1])
    topic = int(match[2]) if match[2] is not None else None
    if abs(chat) >= 2**52 or (topic is not None and (chat > 0 or topic >= 2**31)):
        raise ValueError("Telegram chat or topic ID is out of range")
    return chat, topic


@dataclass(frozen=True, slots=True)
class TelegramConfig:
    """Configuration for one Telegram bot serving an explicit chat allowlist.

    ``origin_label`` is the platform-neutral source label other transports
    render for messages originating here. ``relay_prefix`` controls the
    outbound attribution prefix: unset (``None``, the default) selects the
    renderer-composed cross-transport attribution
    (``[{origin_code}] {sender}/{origin_label}: ``), an explicit empty
    string disables attribution, and any other string is a strict custom
    template prepended to outbound text.
    """

    adapter_id: str
    chat_allowlist: tuple[str, ...]
    bot_token: str = field(default="", repr=False)
    origin_label: str = ""
    relay_prefix: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        return cast(
            Self,
            GenericAdapterRuntimeConfig.from_transport_dict(
                data.get("adapter_id", "telegram"),
                data,
                transport="telegram",
                config_cls=cls,
            ).config,
        )

    def validate(self) -> Self:
        if not isinstance(self.bot_token, str):
            raise ValueError("bot_token must be a string")
        addresses = self.chat_allowlist
        if not isinstance(addresses, tuple) or not addresses:
            raise ValueError("chat_allowlist must contain at least one chat or topic")
        for address in addresses:
            parse_address(address)
        if len(set(addresses)) != len(addresses):
            raise ValueError("chat_allowlist contains duplicate addresses")
        if isinstance(self.origin_label, bool) or not isinstance(
            self.origin_label, str
        ):
            raise ValueError(
                f"origin_label must be a string, got {type(self.origin_label).__name__}"
            )
        if isinstance(self.relay_prefix, bool) or (
            self.relay_prefix is not None and not isinstance(self.relay_prefix, str)
        ):
            raise ValueError("relay_prefix must be a string or unset")
        try:
            validate_relay_prefix(
                self.relay_prefix, truncatable=TRUNCATABLE_RELAY_LABELS
            )
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        return self
