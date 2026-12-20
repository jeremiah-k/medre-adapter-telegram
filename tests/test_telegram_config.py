import os
import pty
import subprocess
import sys

import pytest

from medre.adapters.telegram.config import TelegramConfig, parse_reaction_emoji


def test_parse_reaction_emoji_accepts_emoji_shape_keys():
    assert parse_reaction_emoji("👍") == "👍"
    # A keycap sequence carries an ASCII digit plus non-ASCII format and
    # combining characters, so it stays representable.
    assert parse_reaction_emoji("1️⃣") == "1️⃣"
    assert parse_reaction_emoji("👍🏿") == "👍🏿"


def test_parse_reaction_emoji_refuses_keys_no_transport_can_represent():
    for key in (
        "",
        "x" * 65,
        "+1",
        "like",
        "thumbs up",
        "👍\x07",
    ):
        with pytest.raises(ValueError):
            parse_reaction_emoji(key)


def test_registration_import_does_not_load_configuration_or_storage():
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from importlib.metadata import entry_points

entry = next(ep for ep in entry_points(group="medre.adapters") if ep.name == "telegram")
spec = entry.load()()
assert spec.transport == "telegram"
assert "medre.adapters.telegram.config" not in sys.modules
assert not any(name == "medre.core.storage" or name.startswith("medre.core.storage.")
               for name in sys.modules)
""",
        ],
        check=True,
        timeout=15,
    )


def test_installed_spec_and_fake_are_sdk_free():
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from importlib.metadata import entry_points
from medre.config.model import GenericAdapterRuntimeConfig
from medre.testing.fakes import assert_fake_contract
from medre.adapters.telegram.plugin import adapter_spec

entry = next(ep for ep in entry_points(group="medre.adapters") if ep.name == "telegram")
spec = entry.load()()
sample = spec.sample_config.load()()
runtime = GenericAdapterRuntimeConfig.from_transport_dict(
    "telegram_test", dict(sample.config), transport="telegram", config_cls=spec.config.load()
)
assert runtime.config.chat_allowlist == (sample.channel,)
assert spec == adapter_spec()
assert spec.support_secret_fields == ("bot_token",)
assert_fake_contract(spec)
assert "aiogram" not in sys.modules
""",
        ],
        check=True,
        timeout=15,
    )


@pytest.mark.parametrize(
    "channels",
    [
        (),
        (True,),
        ("001",),
        ("0",),
        ("1", "1"),
        ("4503599627370496",),
        ("123/2",),
        ("-100/0",),
    ],
)
def test_invalid_chat_allowlist(channels):
    with pytest.raises(ValueError):
        TelegramConfig("bridge", channels).validate()


def test_token_is_absent_from_config_repr():
    assert "example-secret" not in repr(
        TelegramConfig("bridge", ("1",), "example-secret")
    )


def test_native_setup_refuses_without_creating_config(tmp_path):
    """A terminal stdin reaches the provider-prompt check, not the tty guard.

    With a pty on stdin, the journey-less spec is refused by core's
    no-provider-prompts check (exit 2) instead of the interactive-terminal
    guard, and any accidental prompt would hang until the timeout instead
    of exiting on EOF.
    """
    output = tmp_path / "bridge.yaml"
    master, slave = pty.openpty()
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "medre",
                "config",
                "native",
                "--transport",
                "telegram",
                "--adapter-id",
                "telegram_bridge",
                "--output",
                str(output),
            ],
            capture_output=True,
            stdin=slave,
            timeout=15,
            text=True,
        )
    finally:
        os.close(master)
        os.close(slave)
    assert result.returncode == 2
    assert "Provider setup journey" not in result.stdout
    assert "has no provider-declared native setup prompts" in result.stderr
    combined = result.stdout + result.stderr
    assert "matrix-telegram" not in combined
    assert "matrix" not in combined.lower()
    assert not output.exists()
