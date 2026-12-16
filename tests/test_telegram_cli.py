"""Address discovery resolves configuration and reports without consuming updates."""

import json
from types import SimpleNamespace

import pytest

from medre.adapters.telegram import cli
from medre.adapters.telegram.config import SAMPLE_CHANNEL, TelegramConfig


class FakeBot:
    """A Bot API boundary returning prepared updates and recording the request."""

    def __init__(self, updates, error=None):
        self.updates = updates
        self.error = error
        self.calls = []
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        self.closed = True
        return False

    async def get_updates(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.updates


def message(text, chat=-1001111111111, topic=None, is_topic=False):
    return SimpleNamespace(
        text=text,
        chat=SimpleNamespace(id=chat),
        is_topic_message=is_topic,
        message_thread_id=topic,
    )


def update(payload):
    return SimpleNamespace(message=payload)


def config(token="secret-token"):
    return TelegramConfig("telegram_bridge", (SAMPLE_CHANNEL,), token)


async def test_execute_matches_chat_and_topic_markers_without_consuming():
    updates = [
        update(message("hello")),
        update(message("medre address")),
        update(message("medre address", chat=-1002222222222, topic=42, is_topic=True)),
        update(message("medre address", chat=-1002222222222, topic=42, is_topic=True)),
        update(None),
    ]
    bot = FakeBot(updates)
    report = await cli.execute(config(), bot_factory=lambda _token: bot)
    assert report.addresses == ("-1001111111111", "-1002222222222/42")
    assert report.updates_seen == 5
    assert bot.calls == [
        {
            "timeout": cli.POLL_SECONDS,
            "request_timeout": cli.REQUEST_TIMEOUT,
            "limit": cli.LIMIT,
        }
    ]
    assert "offset" not in bot.calls[0]
    assert "allowed_updates" not in bot.calls[0]
    assert bot.closed


async def test_execute_requires_a_token_and_names_the_env_override():
    with pytest.raises(cli.UsageError) as raised:
        await cli.execute(TelegramConfig("tg_a", (SAMPLE_CHANNEL,)))
    message_text = str(raised.value)
    assert "MEDRE_ADAPTER__TG_A__BOT_TOKEN" in message_text
    assert "secret" not in message_text


async def test_execute_maps_transport_failures_without_sdk_detail():
    class ExplodingBot:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

        async def get_updates(self, **kwargs):
            raise RuntimeError("http 500 token=abc")

    with pytest.raises(cli.UsageError) as raised:
        await cli.execute(config(), bot_factory=lambda _token: ExplodingBot())
    # aiogram's own exception classes are needed to name the transport
    # failure, so an SDK-free environment reports the missing dependency.
    message_text = str(raised.value)
    assert message_text in (cli.UNREADABLE, cli.MISSING_SDK)
    assert "token=abc" not in message_text


def _missing_sdk_factory(_token):
    raise ModuleNotFoundError("No module named 'aiogram'")


async def test_execute_reports_a_missing_sdk_as_a_dependency_error():
    with pytest.raises(cli.UsageError) as raised:
        await cli.execute(config(), bot_factory=_missing_sdk_factory)
    message_text = str(raised.value)
    assert message_text == cli.MISSING_SDK
    assert "network" not in message_text
    assert "No module named" not in message_text


def test_standalone_help_exits_cleanly(capsys):
    with pytest.raises(SystemExit) as stopped:
        cli.main(["--help"])
    assert stopped.value.code == 0
    assert "address" in capsys.readouterr().out


def test_run_prints_addresses_and_hides_the_token(monkeypatch, capsys):
    monkeypatch.setattr(cli, "selected_config", lambda _options: config())
    monkeypatch.setattr(
        cli, "execute", _async_report(("-1001111111111", "-1001111111111/7"), 2)
    )
    assert cli.run(cli.parser().parse_args(["address"])) == 0
    captured = capsys.readouterr()
    assert captured.out == "-1001111111111\n-1001111111111/7\n"
    assert captured.err == ""
    assert "secret-token" not in captured.out + captured.err


def test_run_prints_machine_readable_results(monkeypatch, capsys):
    monkeypatch.setattr(cli, "selected_config", lambda _options: config())
    monkeypatch.setattr(cli, "execute", _async_report(("-1001111111111",), 1))
    assert cli.run(cli.parser().parse_args(["address", "--json"])) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "addresses": ["-1001111111111"],
        "updates_seen": 1,
    }
    assert captured.err == ""
    assert "secret-token" not in captured.out + captured.err


def test_run_machine_readable_results_match_the_text_contract(monkeypatch, capsys):
    monkeypatch.setattr(cli, "selected_config", lambda _options: config())
    monkeypatch.setattr(cli, "execute", _async_report((), 0))
    assert cli.run(cli.parser().parse_args(["address", "--json"])) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"addresses": [], "updates_seen": 0}
    assert cli.EMPTY_HINT in captured.err
    assert cli.BACKLOG_HINT not in captured.err
    assert "secret-token" not in captured.out + captured.err


def test_run_machine_readable_results_note_a_full_batch(monkeypatch, capsys):
    monkeypatch.setattr(cli, "selected_config", lambda _options: config())
    monkeypatch.setattr(cli, "execute", _async_report(("-1001111111111",), cli.LIMIT))
    assert cli.run(cli.parser().parse_args(["address", "--json"])) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["addresses"] == ["-1001111111111"]
    assert cli.BATCH_NOTE in captured.err
    assert cli.EMPTY_HINT not in captured.err


def test_run_reports_a_missing_marker_as_failure(monkeypatch, capsys):
    monkeypatch.setattr(cli, "selected_config", lambda _options: config())
    monkeypatch.setattr(cli, "execute", _async_report((), 0))
    assert cli.run(cli.parser().parse_args(["address"])) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert cli.EMPTY_HINT in captured.err
    assert cli.BACKLOG_HINT not in captured.err


def test_run_explains_a_full_batch_without_markers(monkeypatch, capsys):
    monkeypatch.setattr(cli, "selected_config", lambda _options: config())
    monkeypatch.setattr(cli, "execute", _async_report((), cli.LIMIT))
    assert cli.run(cli.parser().parse_args(["address"])) == 1
    captured = capsys.readouterr()
    assert cli.EMPTY_HINT in captured.err
    assert cli.BACKLOG_HINT in captured.err


def test_run_notes_a_full_batch_after_matching(monkeypatch, capsys):
    monkeypatch.setattr(cli, "selected_config", lambda _options: config())
    monkeypatch.setattr(cli, "execute", _async_report(("-1001111111111",), cli.LIMIT))
    assert cli.run(cli.parser().parse_args(["address"])) == 0
    captured = capsys.readouterr()
    assert captured.out == "-1001111111111\n"
    assert cli.BATCH_NOTE in captured.err


def test_run_reports_configuration_load_failures(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("MEDRE_HOME", str(tmp_path / "home"))
    options = cli.parser().parse_args(
        ["address", "--config", str(tmp_path / "absent.yaml")]
    )
    assert cli.run(options) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err
    json_options = cli.parser().parse_args(
        ["address", "--json", "--config", str(tmp_path / "absent.yaml")]
    )
    assert cli.run(json_options) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err


def test_selected_config_applies_environment_token(monkeypatch, tmp_path):
    monkeypatch.setenv("MEDRE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MEDRE_ADAPTER__TELEGRAM_BRIDGE__BOT_TOKEN", "env-token")
    options = cli.parser().parse_args(["address"])
    resolved = cli.selected_config(options)
    assert resolved.adapter_id == "telegram_bridge"
    assert resolved.bot_token == "env-token"
    assert not (tmp_path / "home").exists()


def test_selected_config_reads_an_explicit_file(monkeypatch, tmp_path):
    monkeypatch.setenv("MEDRE_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MEDRE_ADAPTER__TELEGRAM_BRIDGE__BOT_TOKEN", raising=False)
    config_file = tmp_path / "bridge.yaml"
    config_file.write_text(
        "runtime:\n"
        "  name: bridge\n"
        "storage:\n"
        "  backend: sqlite\n"
        "adapters:\n"
        "  telegram:\n"
        "    telegram_bridge:\n"
        '      bot_token: "file-token"\n'
        "      chat_allowlist:\n"
        '        - "-1001234567890"\n'
        "routes: {}\n",
        encoding="utf-8",
    )
    options = cli.parser().parse_args(["address", "--config", str(config_file)])
    resolved = cli.selected_config(options)
    assert resolved.bot_token == "file-token"


def test_selected_config_refuses_an_absent_adapter(monkeypatch, tmp_path):
    monkeypatch.setenv("MEDRE_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MEDRE_ADAPTER__TELEGRAM_BRIDGE__BOT_TOKEN", raising=False)
    config_file = tmp_path / "bridge.yaml"
    config_file.write_text(
        "runtime:\n"
        "  name: bridge\n"
        "storage:\n"
        "  backend: sqlite\n"
        "adapters:\n"
        "  telegram:\n"
        "    telegram_bridge:\n"
        "      chat_allowlist:\n"
        '        - "-1001234567890"\n'
        "routes: {}\n",
        encoding="utf-8",
    )
    options = cli.parser().parse_args(
        ["address", "--adapter", "missing", "--config", str(config_file)]
    )
    with pytest.raises(cli.UsageError, match="absent"):
        cli.selected_config(options)


async def test_execute_names_the_env_override_for_a_selected_adapter(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("MEDRE_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MEDRE_ADAPTER__TELEGRAM_BRIDGE__BOT_TOKEN", raising=False)
    options = cli.parser().parse_args(["address", "--adapter", "radio_a"])
    resolved = cli.selected_config(options)
    assert resolved.adapter_id == "radio_a"
    assert resolved.bot_token == ""
    with pytest.raises(cli.UsageError) as raised:
        await cli.execute(resolved)
    assert "MEDRE_ADAPTER__RADIO_A__BOT_TOKEN" in str(raised.value)


def _report(addresses, updates_seen):
    return cli.AddressReport(addresses, updates_seen)


def _async_report(addresses, updates_seen):
    async def execute(_config, **_kwargs):
        return _report(addresses, updates_seen)

    return execute


@pytest.mark.parametrize("chat,topic", [(12345, 42), (-10012345, 0), (-10012345, None)])
async def test_unsupported_topic_is_not_widened_or_reported(chat, topic):
    bot = FakeBot([update(message("medre address", chat, topic, True))])
    report = await cli.execute(config(), bot_factory=lambda _token: bot)
    assert report.addresses == ()
    assert report.unsupported_markers == 1
    assert report.updates_seen == 1


async def test_valid_markers_survive_an_unsupported_private_topic():
    bot = FakeBot(
        [
            update(message("medre address", 12345, 42, True)),
            update(message("medre address", 12345)),
        ]
    )
    report = await cli.execute(config(), bot_factory=lambda _token: bot)
    assert report.addresses == ("12345",)
    assert report.unsupported_markers == 1


@pytest.mark.parametrize("json_output", [False, True])
def test_unsupported_marker_diagnostic_preserves_output_contract(
    monkeypatch, capsys, json_output
):
    async def execute(_config):
        return cli.AddressReport((), cli.LIMIT, unsupported_markers=1)

    monkeypatch.setattr(cli, "selected_config", lambda _options: config())
    monkeypatch.setattr(cli, "execute", execute)
    args = ["address", "--json"] if json_output else ["address"]
    assert cli.run(cli.parser().parse_args(args)) == 1
    captured = capsys.readouterr()
    assert cli.UNSUPPORTED_HINT in captured.err
    assert cli.BACKLOG_HINT in captured.err
    assert cli.EMPTY_HINT not in captured.err
    if json_output:
        assert json.loads(captured.out) == {"addresses": [], "updates_seen": cli.LIMIT}
    else:
        assert captured.out == ""


def test_json_full_batch_without_marker_keeps_backlog_hint(monkeypatch, capsys):
    monkeypatch.setattr(cli, "selected_config", lambda _options: config())
    monkeypatch.setattr(cli, "execute", _async_report((), cli.LIMIT))
    assert cli.run(cli.parser().parse_args(["address", "--json"])) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"addresses": [], "updates_seen": cli.LIMIT}
    assert cli.BACKLOG_HINT in captured.err
