# MEDRE Telegram adapter

Connect a Telegram chat to the Matrix room or radio channel where the rest
of your group already talks. A Telegram bot reads and sends messages in
the chats and forum topics you choose in [MEDRE](https://github.com/jeremiah-k/medre).
It receives updates through long polling, so it can run on a host without
a public webhook endpoint.

## Install

Use Python 3.11 through 3.15. Install MEDRE and the Telegram adapter into the
same Python environment.

```bash
python -m pip install medre medre-adapter-telegram
```

With [uv](https://docs.astral.sh/uv/getting-started/installation/), MEDRE
can install the adapter into its managed environment.

```bash
uv tool install --python 3.12 medre
medre adapters install telegram
```

## Set up a route

You'll need a Telegram bot token. Follow the [setup guide](docs/setup.md) to
configure the bot and try the [two-way Matrix example](examples/matrix-telegram.yaml).
The example uses Python 3.12 or later for the Matrix adapter.

## Messages and attribution

Telegram allows up to 4,096 characters per outbound message, including the
relay prefix. The adapter also respects the route's byte budget. It disables
link previews and supports plain text in private chats, groups, supergroups,
and existing forum topics you list in the configuration.

Replies, reactions, edits, deletes, attachments, and typing notifications
are outside this release.

A message from Matrix can appear as `[MA] River: See you at six`. Add an
`origin_label` to the source adapter to show a name like `[MA] River/Workshop:`.
On the destination adapter, omit `relay_prefix` for the default, use
`relay_prefix: ""` to turn the prefix off, or provide a custom template. The
renderer refuses a message if the prefix leaves no space for any of its body.

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md) for package tests and release validation.
