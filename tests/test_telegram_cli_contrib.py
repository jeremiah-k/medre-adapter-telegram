"""Provider management works through MEDRE without a separate exposed executable."""

import argparse
import subprocess
import sys

import pytest
from medre.cli import contrib

from medre.adapters.telegram import cli
from medre.adapters.telegram.plugin import adapter_spec


def core_parser(monkeypatch):
    """Register the actual provider through core's contribution isolation checks."""
    monkeypatch.setattr(contrib, "iter_adapter_specs", lambda: (adapter_spec(),))
    monkeypatch.setattr(contrib, "get_adapter_spec", lambda _: adapter_spec())
    result = argparse.ArgumentParser(prog="medre")
    failures = contrib.register_adapter_contributors(
        result.add_subparsers(dest="command")
    )
    assert not failures
    return result


def test_core_help_requires_no_sdk_or_token(monkeypatch, capsys):
    parser = core_parser(monkeypatch)
    monkeypatch.setattr(
        cli, "selected_config", lambda _: pytest.fail("token resolved for help")
    )
    with pytest.raises(SystemExit) as stopped:
        parser.parse_args(["adapter", "telegram", "--help"])
    assert stopped.value.code == 0
    assert "address" in capsys.readouterr().out


def test_standalone_and_core_arguments_match(monkeypatch):
    argv = ["address", "--adapter", "tg", "--config", "bridge.yaml", "--json"]
    standalone = cli.parser().parse_args(argv)
    nested = core_parser(monkeypatch).parse_args(["adapter", "telegram", *argv])
    assert nested.command == "adapter"
    assert nested.adapter_command == "telegram"
    assert nested.adapter_telegram_command == standalone.command
    for key, value in vars(standalone).items():
        if key != "command":
            assert getattr(nested, key) == value


@pytest.mark.parametrize("code", [0, 1, 130])
def test_core_dispatch_preserves_status_and_namespace(monkeypatch, code):
    parsed = core_parser(monkeypatch).parse_args(
        ["adapter", "telegram", "address", "--json"]
    )
    captured = []

    def run(options):
        captured.append(options)
        return code

    monkeypatch.setattr(cli, "run", run)
    with pytest.raises(SystemExit) as stopped:
        contrib.dispatch_contribution(parsed)
    assert stopped.value.code == code
    assert captured[0].command == "address"
    assert captured[0].json
    assert parsed.command == "adapter"


def test_registration_does_not_import_the_sdk():
    script = """
import importlib.abc
import sys
class BlockSdk(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] == 'aiogram':
            raise AssertionError('SDK imported for help: ' + fullname)
sys.meta_path.insert(0, BlockSdk())
from medre.adapters.telegram.cli_contrib import register_cli
import argparse
parser = argparse.ArgumentParser()
register_cli(parser)
parser.parse_args(['--help'])
"""
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=10
    )
    assert result.returncode == 0, result.stderr
    assert "address" in result.stdout
