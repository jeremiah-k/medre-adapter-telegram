"""Telegram adapter fetch error surface.

The Bot API client (aiogram over aiohttp) raises a bounded set of
exception families for recoverable fetch conditions; the adapter's
ingress path catches exactly this family and treats it as transient.
Anything outside the family is an adapter or API contract bug and
propagates without consuming the bounded retry budget.
"""

from __future__ import annotations

_FETCH_TRANSIENT_ERRORS: tuple[type[BaseException], ...] | None = None


def fetch_transient_errors() -> tuple[type[BaseException], ...]:
    """Resolve the recoverable fetch transport families.

    The plugin and the offline fake import without the Bot API stack, so
    the SDK-boundary names resolve on the first transient catch and
    degrade to the bare socket families when the stack is not installed
    — without the SDK, its exception types cannot occur.
    ``Bot.make_request`` maps aiohttp client errors and request timeouts
    onto ``TelegramNetworkError``, 5xx responses surface as
    ``TelegramServerError``, 429 as ``TelegramRetryAfter``, and
    ``stream_content`` re-raises redacted aiohttp client errors; raw
    socket failures or the caller's transfer deadline surface as
    ``OSError``/``TimeoutError``. A transfer permit acquisition timeout
    subclasses ``TimeoutError`` and is transient with the rest.
    """
    global _FETCH_TRANSIENT_ERRORS
    if _FETCH_TRANSIENT_ERRORS is None:
        errors: list[type[BaseException]] = []
        try:
            from aiogram.exceptions import (
                TelegramNetworkError,
                TelegramRetryAfter,
                TelegramServerError,
            )
        except ModuleNotFoundError:
            pass
        else:
            errors += [TelegramNetworkError, TelegramServerError, TelegramRetryAfter]
        try:
            from aiohttp.client_exceptions import ClientError
        except ModuleNotFoundError:
            pass
        else:
            errors.append(ClientError)
        _FETCH_TRANSIENT_ERRORS = tuple(errors) + (OSError, TimeoutError)
    return _FETCH_TRANSIENT_ERRORS
