"""SDK-free parser contribution for MEDRE-managed Telegram commands."""

from __future__ import annotations

import argparse


def configure_parser(result: argparse.ArgumentParser, *, command_dest: str) -> None:
    """Share arguments while preserving the caller's dispatch namespace."""
    result.description = (
        "Discover Telegram chat and topic addresses for route configuration."
    )
    commands = result.add_subparsers(dest=command_dest, required=True)
    command = commands.add_parser(
        "address",
        help="Print chat or CHAT_ID/TOPIC_ID addresses without consuming updates",
    )
    command.add_argument(
        "--adapter",
        default="telegram_bridge",
        help="MEDRE adapter instance ID (default: telegram_bridge)",
    )
    command.add_argument(
        "--config", help="Read the bot token from this MEDRE configuration"
    )
    command.add_argument(
        "--json",
        action="store_true",
        help=(
            "Print machine-readable results; the exit status and stderr hints "
            "match the text output"
        ),
    )


def register_cli(parser: argparse.ArgumentParser) -> None:
    """Configure the core-owned medre adapter telegram namespace without SDK imports."""
    configure_parser(parser, command_dest="adapter_telegram_command")


def dispatch_cli(args: argparse.Namespace) -> bool:
    """Run the selected provider operation without altering core's parsed namespace."""
    if args.command != "adapter" or args.adapter_command != "telegram":
        return False
    from .cli import run

    options = argparse.Namespace(**vars(args))
    options.command = args.adapter_telegram_command
    raise SystemExit(run(options))
