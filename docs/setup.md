# Set up a Telegram route

This guide connects one Telegram chat or forum topic to a second adapter
in MEDRE. The second adapter can be any installed transport; the Matrix
example near the end is only one pairing, and complete configuration
templates for many pairings are indexed in
[`examples/README.md`](../examples/README.md). Use a test chat and a bot
dedicated to the bridge while you confirm the routes and permissions.

## Create the bot

Create a bot with [BotFather](https://t.me/BotFather) and keep its token
private. For a private chat, open the chat and send the bot a message.
For groups, add the bot and configure its
[privacy mode](https://core.telegram.org/bots/features#privacy-mode) so
it can see ordinary messages. Reaction updates arrive only while the
bot is an administrator of that group or supergroup, so promote it when
reactions should bridge. A forum topic is a thread in a supergroup
with topics enabled; add the bot to that supergroup.

## Install MEDRE and the adapter

With [uv](https://docs.astral.sh/uv/getting-started/installation/),
install MEDRE as a tool and add the adapter to the same environment:

```sh
uv tool install medre
medre adapters install telegram
```

The adapter supports Python 3.11 through 3.15. A virtualenv with
`python -m pip install medre medre-adapter-telegram` works as well.

## Provide the bot token

Set the token in the environment of every `medre` command. The variable
is scoped to the adapter instance, and `telegram_bridge` is the instance
ID used throughout this guide:

```sh
export MEDRE_ADAPTER__TELEGRAM_BRIDGE__BOT_TOKEN="TOKEN-FROM-BOTFATHER"
```

The token stays out of configuration files.

## Find the chat or topic address

This step requires an adapter build that includes the address command.
Check `medre adapter telegram address --help` before continuing. If your
installed release does not include it, use a verified source revision
containing the command with MEDRE's source-catalog installation workflow,
or wait for the corresponding adapter release.

Send the text `medre address` in the chat or topic you want to bridge,
then run the adapter's address command before starting MEDRE:

```sh
medre adapter telegram address
```

The command resolves the bot token the way the runtime does and prints
each chat as a `CHAT_ID` and each forum topic as `CHAT_ID/TOPIC_ID`,
such as `-1001234567890` or `-1001234567890/42`. Keep the leading minus
sign on groups and supergroups.

The command performs one bounded, non-consuming Bot API request: no
offset or `allowed_updates` parameter is sent, so Telegram keeps every
update pending for the runtime poller and retains its existing update
subscription. The subscription must include messages. Private-chat topic
addresses are not supported by this adapter; use an ordinary private chat
or a forum topic in a supergroup.

Use it with the same bot and only while its poller is stopped. A full batch
without a marker can mean older updates precede it, and repeating the
command does not advance that batch. Prefer letting the original poller
process its backlog, then stop it and send a fresh marker, or use a
disposable bot with no pending updates. Advancing `getUpdates` with a
higher offset acknowledges older updates, and dropping pending updates
discards them; neither is part of this command. Do not discard updates
belonging to another deployment.

## Author the connection

Create a private working directory and a `connections.yaml` naming the
chats and topics the adapter may read and write:

```yaml
adapters:
  telegram:
    telegram_bridge:
      chat_allowlist:
        - "-1001234567890"
        # Forum topics use CHAT_ID/TOPIC_ID:
        # - "-1001234567890/42"
routes: {}
```

Validate it from the working directory:

```sh
medre config check --config connections.yaml
medre adapters check --config connections.yaml
```

## Options

| Key              | Default          | What it changes                                                                       | When to touch it                                                         |
| ---------------- | ---------------- | ------------------------------------------------------------------------------------- | ------------------------------------------------------------------------ |
| `chat_allowlist` | required         | The chats and topics (`CHAT_ID`, `CHAT_ID/TOPIC_ID`) this instance may read and write | Every route; discovered addresses only                                   |
| `bot_token`      | empty            | The BotFather token; sensitive                                                        | Every deployment, through the environment override only                  |
| `origin_label`   | empty            | Label for this origin in the attribution prefix the other transport renders           | Naming this chat in mixed bridges                                        |
| `relay_prefix`   | composed default | Outbound attribution template; an explicit empty string disables the prefix           | Custom presentation                                                      |
| `enabled`        | `true`           | Whether core starts this instance                                                     | Temporarily suspending one leg of a bridge                               |
| `adapter_id`     | the instance key | Identifier used by environment overrides and routes                                   | Keep it identical to the instance key unless a layout requires otherwise |

## Pair with a second adapter

Install the second adapter into the same environment with
`medre adapters install <transport>`. If the second adapter declares an
offline native setup form, extend the draft into a new file with the
provider's guided form and generate the route from that file:

```sh
medre config native --transport <transport> --adapter-id <adapter_id> \
  --config connections.yaml --output connections-2.yaml
medre config bridge --config connections-2.yaml --output bridge.yaml
```

Otherwise, add its connection settings to `connections.yaml` following
that adapter's setup guide, then generate the route from the draft:

```sh
medre config bridge --config connections.yaml --output bridge.yaml
```

Select the source and destination adapter instances and map the
conversation addresses when prompted. The command previews the plan
offline and writes a validated `bridge.yaml` without overwriting an
existing file. Check the plan and start the route:

```sh
medre routes plan --config bridge.yaml
medre run --config bridge.yaml
```

Send a text message in each direction using human accounts to confirm
the route. Also send a message in a chat or topic outside the allowlist
that the bot can read, and confirm it stays there.

## Pair with a Matrix room (optional)

The [Matrix example](../examples/matrix-telegram.yaml) is a complete
route file pairing the Telegram adapter with the Matrix adapter. Install
both adapters, then follow the
[Matrix adapter setup guide](https://github.com/jeremiah-k/medre-adapter-matrix/blob/main/docs/setup.md)
for the Matrix account, credentials, and room. Use an unencrypted Matrix
room for the example, and replace the Telegram address in the allowlist
and route with the value from the address command.

## Operating cautions

Use one poller per bot token. Remove any existing webhook through its
original deployment before switching the bot to MEDRE. If polling
reports a conflict, check for another running process or webhook and
restart after resolving it.

If Telegram migrates a group to a supergroup, update the allowlist and
route with the replacement chat ID before sending again.

Telegram retains pending updates for up to 24 hours. MEDRE can receive
those updates after restart and deduplicates them by native identity. If
MEDRE reports unknown send acceptance, check the destination before
replaying the message.
