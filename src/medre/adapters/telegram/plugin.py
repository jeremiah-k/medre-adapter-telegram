"""Declarative entry point for the Telegram adapter."""

from medre.adapter_spec import (
    AdapterSample,
    AdapterSpec,
    NativeSetupInstructions,
    NativeSetupStep,
    SymbolRef,
)


def sample_config() -> AdapterSample:
    from .config import SAMPLE_CHANNEL

    return AdapterSample(
        config={"chat_allowlist": [SAMPLE_CHANNEL]}, channel=SAMPLE_CHANNEL
    )


def adapter_spec() -> AdapterSpec:
    package = "medre.adapters.telegram"
    return AdapterSpec(
        transport="telegram",
        # Declared literally; reading the core constant would hide API mismatches.
        api_version=1,
        config=SymbolRef(f"{package}.config", "TelegramConfig"),
        runtime_config=None,
        adapter=SymbolRef(f"{package}.adapter", "TelegramAdapter"),
        fake_adapter=SymbolRef(f"{package}.fake", "FakeTelegramAdapter"),
        renderer_factory=SymbolRef(f"{package}.renderer", "build_telegram_renderer"),
        dependency_probe=None,
        distribution="aiogram",
        import_names=("aiogram",),
        sdk_import_roots=("aiogram",),
        native_namespace_reader=SymbolRef(f"{package}.events", "namespace"),
        versioned_namespace_reader=SymbolRef(f"{package}.events", "versioned"),
        attribution_projector=SymbolRef(f"{package}.events", "attribution"),
        native_setup_instructions=NativeSetupInstructions(
            title="Telegram bot and chat address",
            summary=(
                "Create a bot with BotFather and use one long poller per bot token. "
                "In the adapter's Matrix example, use an exact quoted chat ID or "
                "CHAT_ID/TOPIC_ID in the allowlist and route. "
                "Provide the bot token through the bridge's environment."
            ),
            steps=(
                NativeSetupStep(
                    "medre run --config matrix-telegram.yaml",
                    "Start the route after following the adapter setup guide and checking the configuration.",
                    "Verify the route with a text message from each side.",
                ),
            ),
        ),
        sample_config=SymbolRef(f"{package}.plugin", "sample_config"),
        cli_register=SymbolRef(f"{package}.cli_contrib", "register_cli"),
        cli_dispatch=SymbolRef(f"{package}.cli_contrib", "dispatch_cli"),
        support_secret_fields=("bot_token",),
        support_endpoint_fields=("chat_allowlist",),
    )
