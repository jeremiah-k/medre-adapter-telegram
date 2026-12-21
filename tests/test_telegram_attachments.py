"""Telegram attachment leg: capability, decode, budgets, and delivery.

The Bot API surface pins this leg: bot-received files download through
``getFile`` with its 20 MB server ceiling, and outbound media travels
through ``sendDocument``/``sendPhoto``. Bytes are verified by downloading
them bounded and hashing them; core computes the authoritative content
identity from the same bytes.
"""

from medre.adapters.telegram.profile import CAPABILITIES


def test_capabilities_declare_native_attachment_carry():
    """Telegram bots fetch bot-received files and carry retained bytes."""
    assert CAPABILITIES.attachments is True
