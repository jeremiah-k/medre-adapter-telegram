"""Non-consuming Telegram address discovery through the Bot API."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from medre.config.errors import (
    ConfigFileError,
    ConfigNotFoundError,
    ConfigValidationError,
)
from medre.config.paths import resolve

from .config import CONFLICT, SAMPLE_CHANNEL, TelegramConfig, parse_address

MARKER = "medre address"
POLL_SECONDS = 10
REQUEST_TIMEOUT = 15
LIMIT = 100
UNREADABLE = (
    "Could not read updates; check the network connection and that no other "
    "process is polling the bot"
)
MISSING_SDK = (
    "The aiogram package is not installed; install the Telegram adapter "
    "with its dependencies and run the command again"
)
EMPTY_HINT = (
    "No marker message was found; send medre address in the chat or topic, "
    "then run the command again. The bot's existing update subscription must "
    "include messages."
)
BATCH_NOTE = (
    "The request returned a full batch of pending updates; Telegram delivers "
    "them oldest-first, so markers newer than this batch sit beyond it."
)
UNSUPPORTED_HINT = (
    "Ignored marker messages with unsupported chat/topic addresses; use a "
    "private chat without topics, a group, or a supported supergroup topic."
)
BACKLOG_HINT = (
    "Let the original poller process its backlog, then stop it and send a "
    "fresh marker, or use a disposable bot with no pending updates."
)


class UsageError(ValueError):
    """An operator error with an adapter-authored, safe explanation."""


@dataclass(frozen=True, slots=True)
class AddressReport:
    """Chat and topic addresses seen in one non-consuming Bot API batch."""

    addresses: tuple[str, ...]
    updates_seen: int
    unsupported_markers: int = 0


def parser() -> argparse.ArgumentParser:
    """Build the standalone parser from the same argument definitions as MEDRE."""
    from .cli_contrib import configure_parser

    result = argparse.ArgumentParser(prog="medre-adapter-telegram")
    configure_parser(result, command_dest="command")
    return result


def selected_config(options: argparse.Namespace) -> TelegramConfig:
    """Resolve the addressed adapter's configuration without native I/O."""
    from medre.config.env import apply_env_overrides
    from medre.config.loader import load_config, parse_runtime_config

    paths = resolve()
    if options.config:
        loaded, _, paths = load_config(options.config)
    else:
        loaded = parse_runtime_config(
            {
                "adapters": {
                    "telegram": {options.adapter: {"chat_allowlist": [SAMPLE_CHANNEL]}}
                },
                "routes": {},
            },
            paths,
        )
    loaded = apply_env_overrides(loaded)
    item = loaded.adapters.for_transport("telegram").get(options.adapter)
    if item is None:
        raise UsageError(
            "The selected Telegram adapter is absent from the configuration"
        )
    config = item.config
    if not isinstance(config, TelegramConfig):
        raise UsageError("The selected adapter is not a Telegram configuration")
    return config


def no_token_message(adapter_id: str) -> str:
    """Name the instance-scoped environment variable for the missing token."""
    from medre.config.env import normalize_adapter_id

    env_name = f"MEDRE_ADAPTER__{normalize_adapter_id(adapter_id)}__BOT_TOKEN"
    return (
        f"No bot token is configured for adapter {adapter_id!r}; set {env_name} "
        "in the environment or pass --config with a configuration that "
        "supplies bot_token"
    )


def _default_bot_factory(token: str) -> Any:
    from aiogram import Bot

    return Bot(token)


def _lookup_failure(exc: Exception) -> UsageError:
    """Translate SDK failures into operator-facing text without SDK detail."""
    if isinstance(exc, ImportError):
        return UsageError(MISSING_SDK)
    try:
        from aiogram.exceptions import (
            TelegramConflictError,
            TelegramUnauthorizedError,
        )
        from aiogram.utils.token import TokenValidationError
    except ImportError:
        return UsageError(MISSING_SDK)
    if isinstance(exc, (TokenValidationError, TelegramUnauthorizedError)):
        return UsageError(
            "Telegram rejected the bot token; check the configured credential"
        )
    if isinstance(exc, TelegramConflictError):
        return UsageError(CONFLICT)
    return UsageError(UNREADABLE)


async def execute(
    config: TelegramConfig,
    *,
    bot_factory: Callable[[str], Any] | None = None,
) -> AddressReport:
    """Read one Bot API batch without confirming any update."""
    token = config.bot_token
    if not token:
        raise UsageError(no_token_message(config.adapter_id))
    factory = bot_factory if bot_factory is not None else _default_bot_factory
    try:
        async with factory(token) as bot:
            updates = await bot.get_updates(
                timeout=POLL_SECONDS,
                request_timeout=REQUEST_TIMEOUT,
                limit=LIMIT,
            )
    except Exception as exc:
        raise _lookup_failure(exc) from None
    addresses: list[str] = []
    unsupported_markers = 0
    for update in updates:
        message = getattr(update, "message", None)
        if message is None or message.text != MARKER:
            continue
        topic = message.message_thread_id if message.is_topic_message else None
        # A topic marker without a thread ID must not become a broader chat address.
        if message.is_topic_message and topic is None:
            unsupported_markers += 1
            continue
        address = (
            str(message.chat.id) if topic is None else f"{message.chat.id}/{topic}"
        )
        try:
            parse_address(address)
        except ValueError:
            unsupported_markers += 1
            continue
        if address not in addresses:
            addresses.append(address)
    return AddressReport(tuple(addresses), len(updates), unsupported_markers)


def main(argv: list[str] | None = None) -> int:
    """Run the standalone provider entry point."""
    return run(parser().parse_args(argv))


def run(options: argparse.Namespace) -> int:
    """Execute parsed commands with the provider's shared cleanup and error policy."""
    try:
        report = asyncio.run(execute(selected_config(options)))
    except KeyboardInterrupt:
        return 130
    except (
        ConfigFileError,
        ConfigNotFoundError,
        ConfigValidationError,
        UsageError,
    ) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except Exception:
        print(
            "Telegram address lookup failed; check the adapter configuration",
            file=sys.stderr,
        )
        return 1
    hints: list[str] = []
    if report.unsupported_markers:
        hints.append(UNSUPPORTED_HINT)
    if not report.addresses:
        if not report.unsupported_markers:
            hints.append(EMPTY_HINT)
        if report.updates_seen >= LIMIT:
            hints.append(BACKLOG_HINT)
    elif report.updates_seen >= LIMIT:
        hints.append(BATCH_NOTE)
    if options.json:
        print(
            json.dumps(
                {
                    "addresses": list(report.addresses),
                    "updates_seen": report.updates_seen,
                }
            )
        )
    else:
        for address in report.addresses:
            print(address)
    for hint in hints:
        print(hint, file=sys.stderr)
    return 0 if report.addresses else 1
