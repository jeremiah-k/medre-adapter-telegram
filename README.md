# MEDRE Telegram adapter

Connect a Telegram chat or forum topic to any other adapter in
[MEDRE](https://github.com/jeremiah-k/medre): pair it with Matrix,
Meshtastic, or the transport the rest of your group already talks on. A
Telegram bot reads and sends messages in the chats and forum topics you
choose. It receives updates through long polling, so it can run on a
host without a public webhook endpoint.

## Install

With [uv](https://docs.astral.sh/uv/getting-started/installation/),
install MEDRE as a tool and add the adapter to the same environment:

```bash
uv tool install medre
medre adapters install telegram
```

The adapter supports Python 3.11 through 3.15. A virtualenv with
`python -m pip install medre medre-adapter-telegram` works as well.

## Set up a route

Create a bot with [BotFather](https://t.me/BotFather), then follow the
[setup guide](docs/setup.md) to provide the token, look up chat and
topic addresses with `medre adapter telegram address`, and pair the
adapter with a second transport. The repository also ships an optional
[two-way Matrix example](examples/matrix-telegram.yaml), and the
[example index](examples/README.md) lists every shipped pairing template
for this adapter.

## Messages and attribution

Telegram allows up to 4,096 characters per outbound message, including
the relay prefix. The renderer truncates the prefix and body together
within the effective budget instead of cutting only the body, and
refuses a message if the prefix leaves no space for any of its body. It
disables link previews and supports plain text in private chats, groups,
supergroups, and existing forum topics you list in the configuration.

Replies are delivered as native Telegram replies when core binds the
destination target in the route's declared chat or topic scope; without
a bound target in that scope the reply degrades to a readable inline
`[replying to: ...]` prefix in the message body.

While core holds a typing lease for an allowlisted chat or topic, the
adapter shows the native composing indicator with one `typing` chat
action. A lease shorter than the indicator's own lifetime makes no
call. Clearing the lease makes no call either: Telegram offers no
explicit stop, and the indicator expires on its own after a few
seconds. The indicator's window starts when Telegram accepts the
request and cannot be cut short, so a lease that clears early, or a
slow acceptance, can leave the indicator visible a few seconds past
the lease.

Reactions are delivered natively when core binds the destination
message in the route's declared scope: the relay account sets the
bound emoji as its single reaction on that message. A reaction without a bound target, or a canonical key
that cannot be an emoji at all (plain ASCII text such as `+1`), stays
a readable inline `reacted ...` description; a wire-refused emoji
fails the delivery closed instead of posting text noise.

Inbound, a user reaction becomes a canonical reaction event attributed
to the reacting user. Telegram reports reactions only in chats where
the bot is an administrator, carries no topic identity for a reaction
(so only bare-chat routes admit them), and never delivers updates for
reactions set by bots. Removal updates do arrive, but they carry no
replacement reaction to decode, so the adapter skips them.

Edits arrive natively: an edited Telegram message becomes its own
canonical edit event that references the original message, so other
transports see the correction. Incoming edits from other transports
render as readable `[edit of: ...]` text, because the adapter cannot
rewrite an existing Telegram message in place.

Forum-topic routes name `CHAT_ID/TOPIC_ID`, while Telegram identifies
each message by its bare chat, so core binds no native target on a
topic route: replies and reactions degrade there to the inline forms
described above, and an incoming edit fallback from another transport
is suppressed instead of rendered. The declared scope gates the other
direction too: a native copy that lives in a forum topic refuses the
chat-only route's native reply or reaction target and keeps the same
inline forms.

Deletes are outside this release.

Attachments are in this release. An inbound photo, video, animation,
audio, voice note, video note, or document becomes a canonical file
event carrying its declared descriptor, its caption, and, for album
members, the shared media group id — one event per member. While the
runtime attachment policy (`attachments.enabled`) is enabled, the bytes
are fetched under the policy's transfer budget and stored for delivery; a
disabled policy, a
message recovered from history, a size above the policy's byte budget
(including Telegram's own 20 MB download ceiling), or a fetch that is
refused or keeps failing admits the same event with an honest
unavailable descriptor instead. Outbound, a retained image that fits
Telegram's photo limits travels as a photo; every other retained
attachment travels as a document, which preserves the bytes exactly and
carries the source filename. The caption and the reply context ride the
same media message, and a deleted reply target degrades to one
standalone re-send that keeps the reply context inline.

A message from Matrix can appear as `[MA] River: See you at six`. Add an
`origin_label` to the source adapter to show a name like `[MA] River/Workshop:`.
On the destination adapter, omit `relay_prefix` for the default, use
`relay_prefix: ""` to turn the prefix off, or provide a custom template.

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md) for package tests and release validation.
