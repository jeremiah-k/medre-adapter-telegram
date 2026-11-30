"""Declarative entry point for the Telegram adapter."""

from medre.adapter_spec import (
    ADAPTER_API_VERSION,
    AdapterSample,
    AdapterSpec,
    SymbolRef,
)

from .config import SAMPLE_CHANNEL


def sample_config() -> AdapterSample:
    return AdapterSample(
        config={"chat_allowlist": [SAMPLE_CHANNEL]}, channel=SAMPLE_CHANNEL
    )


def adapter_spec() -> AdapterSpec:
    package = "medre.adapters.telegram"
    return AdapterSpec(
        transport="telegram",
        api_version=ADAPTER_API_VERSION,
        config=SymbolRef(f"{package}.config", "TelegramConfig"),
        runtime_config=None,
        adapter=SymbolRef(f"{package}.adapter", "TelegramAdapter"),
        fake_adapter=SymbolRef(f"{package}.fake", "FakeTelegramAdapter"),
        renderer_factory=None,
        dependency_probe=None,
        distribution="aiogram",
        import_names=("aiogram",),
        sdk_import_roots=("aiogram",),
        native_namespace_reader=SymbolRef(f"{package}.events", "namespace"),
        versioned_namespace_reader=SymbolRef(f"{package}.events", "versioned"),
        attribution_projector=SymbolRef(f"{package}.events", "attribution"),
        sample_config=SymbolRef(f"{package}.plugin", "sample_config"),
        support_secret_fields=("bot_token",),
        support_endpoint_fields=("chat_allowlist",),
    )
