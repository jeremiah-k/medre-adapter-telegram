# medre-adapter-telegram

The Telegram adapter for MEDRE. This repository is a deliberate seed: it
carries the shared family tooling and no adapter code yet.

## Plan

The adapter is a first-party presentation adapter: one bidirectional
plain-text route first, qualified through released MEDRE.

- Receive through Bot API long polling for text in explicitly allowed
  private chats, groups, and supergroups.
- Send plain text to an explicit chat or an existing forum topic, with
  previews disabled.
- The SDK contract target is aiogram 3.34.0 with direct Bot API methods;
  wheel installation, resolved Python support and the required methods
  qualify before any adapter code.
- Operator prerequisites: one consumer per bot token, no active webhook,
  bot membership, and the appropriate group privacy mode.

Channel posts, webhooks, reactions, and user-account clients stay deferred
until the chat path is proven.
[Telegram Bot API](https://core.telegram.org/bots/api),
[Telegram bot FAQ](https://core.telegram.org/bots/faq).

## Development

The shared Trunk quality gate is the only tooling active in this seed:

```bash
.trunk/trunk check --fix --all
.trunk/trunk check --all --no-fix --ci
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for the workflow and the phase gate.
