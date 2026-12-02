# MEDRE Telegram adapter

Bridge plain-text messages between selected Telegram chats or forum topics and
other MEDRE adapters. The bot receives updates through long polling.

See the [setup guide](docs/setup.md) for bot setup, token configuration, and a
[bidirectional Matrix route](examples/matrix-telegram.yaml).

## Capabilities

Bidirectional text in explicitly listed private chats, groups, supergroups, and
existing forum topics, up to 4,096 characters per outbound message. Outbound link
previews are disabled. Replies, reactions, edits, deletes, attachments, typing
notifications, and webhook receive mode are outside this release.

A message whose text budget cannot accommodate any body text with its relay
prefix is refused. Custom templates support numeric truncation of `sender`,
`sender_short`, and `origin_label` in Unicode code points.

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md) for package tests and release validation.
