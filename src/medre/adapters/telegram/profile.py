"""Capability declaration shared by real and fake Telegram instances."""

from importlib.metadata import version

from medre.core.contracts import AdapterCapabilities

VERSION = version("medre-adapter-telegram")
CAPABILITIES = AdapterCapabilities(
    replies="native",
    reactions="unsupported",
    edits="unsupported",
    deletes="unsupported",
    topic_rooms=True,
    max_text_chars=4_096,
    typing=True,
)
