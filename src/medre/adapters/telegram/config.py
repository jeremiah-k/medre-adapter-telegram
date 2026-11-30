"""SDK-free configuration and addressing for Telegram chats and forum topics."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Self, cast

from medre.config.model import GenericAdapterRuntimeConfig

SAMPLE_CHANNEL = "-1001234567890"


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
    adapter_id: str
    chat_allowlist: tuple[str, ...]
    bot_token: str = field(default="", repr=False)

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
        return self
