# Repository guidelines

This repository is a phase-gated seed for the Telegram adapter. Runtime code
will live under `src/medre/adapters/telegram` once the aiogram Bot API
contract is qualified; platform behavior belongs to the SDK contract tests,
not here. Read [CONTRIBUTING.md](CONTRIBUTING.md) for the phase gate and
quality gate.

Use the committed executable launcher for quality checks:

```bash
.trunk/trunk check --fix --all
.trunk/trunk check --all --no-fix --ci
```

Run `.trunk/trunk upgrade` when refreshing tools, then fix and check before
committing. Python policy lives in `pyproject.toml` once it exists; tool
versions live in `.trunk/trunk.yaml`. Preserve published schema bytes and
upstream launcher bytes.

Bot tokens reach the adapter through `MEDRE_ADAPTER__<TOKEN>__BOT_TOKEN`
environment overrides and never enter Git; Telegram credentials occur in the
API URL path, so redact them from diagnostics, tracebacks and HTTP
instrumentation. Keep identities, local state, `.zcode/`, `.core/` and
generated reports outside Git. Keep each commit focused on one concern.
