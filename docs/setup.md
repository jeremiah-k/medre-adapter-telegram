# Set up a Telegram route

This guide connects one Telegram conversation to a Matrix room in both
directions. Use a test room and a bot dedicated to the bridge while you
confirm the routes and permissions.

1. Create a bot with [BotFather](https://t.me/BotFather). For a private chat,
   open the chat and send the bot a message. For groups, add the bot and
   configure its [privacy mode](https://core.telegram.org/bots/features#privacy-mode)
   so it can see ordinary messages.
2. Create a private working directory and a Python 3.12 environment for the
   Matrix example, then install MEDRE and both adapters from PyPI:

   ```sh
   python3.12 -m venv .venv
   . .venv/bin/activate
   python -m pip install medre medre-adapter-matrix medre-adapter-telegram
   ```

3. Set `MEDRE_ADAPTER__TELEGRAM_BRIDGE__BOT_TOKEN` to the token from BotFather
   in the process environment, then [find the chat or topic ID](#find-a-chat-or-topic-id).
   Keep the leading minus sign on groups and supergroups. For a forum topic,
   use `CHAT_ID/TOPIC_ID` such as `"-1001234567890/42"`. Copy
   [the example route](../examples/matrix-telegram.yaml) into the working
   directory. Replace the Telegram address in the allowlist and route, then
   set the Matrix server, user and room values. Use an unencrypted Matrix room
   for this example.
4. Put the Matrix credentials under the bridge's private MEDRE home. Use
   a dedicated Matrix account with access to the room.

   ```sh
   umask 077
   export MEDRE_HOME="$PWD/medre-state"
   export XDG_CONFIG_HOME="$PWD/medre-config"
   medre adapter matrix auth login
   ```

   Enter the Matrix account and password when prompted. If the homeserver
   needs an explicit HTTPS URL, use `--homeserver URL --user MXID --password-stdin`
   and supply the password from a private file or secret manager. The
   command stores the access token and device ID together in the private
   config directory for the runtime to load.

5. Check and start the route from the working directory.

   ```sh
   medre adapters check --config matrix-telegram.yaml
   medre config check --config matrix-telegram.yaml
   medre routes plan --config matrix-telegram.yaml
   medre run --config matrix-telegram.yaml
   ```

Use one poller per bot token. Remove any existing webhook through its original
deployment before switching it to MEDRE. If polling reports a conflict,
check for another running process or webhook and restart after resolving it.
If Telegram migrates a group to a supergroup, update the allowlist and route
with the replacement chat ID before sending again.

Send a text message in each direction using human accounts. Send a message
in an unlisted chat or topic the bot can read and confirm it stays there.
Telegram retains pending updates for up to 24 hours. MEDRE can receive those
updates after restart and deduplicates them by native identity. If MEDRE
reports unknown send acceptance, check the destination before replaying the
message.

## Find a chat or topic ID

With aiogram installed and the bot token in the environment, send the text
`medre address` in the chat or topic you want to bridge. Run this command
before starting MEDRE. Use it with the same bot and only while its poller
is stopped.

```sh
python - <<'PYTHON'
import asyncio
import os
import sys

from aiogram import Bot


async def main():
    async with Bot(os.environ["MEDRE_ADAPTER__TELEGRAM_BRIDGE__BOT_TOKEN"]) as bot:
        updates = await bot.get_updates(
            timeout=10, request_timeout=15, allowed_updates=["message"], limit=100
        )
        found = False
        for update in updates:
            message = update.message
            if message is None or message.text != "medre address":
                continue
            found = True
            if message.is_topic_message and message.message_thread_id is not None:
                print(f"{message.chat.id}/{message.message_thread_id}")
            else:
                print(message.chat.id)
        if not found and len(updates) == 100:
            print("The first 100 pending updates contain no marker; see recovery below.", file=sys.stderr)


try:
    asyncio.run(main())
except Exception:
    raise SystemExit("Could not read updates. Check the bot token, webhook and poller.") from None
PYTHON
```

The command prints matching addresses and leaves the updates unconfirmed.
A full batch without a marker can mean older updates precede it. Repeating the
command without an offset does not advance that batch. Prefer letting the
original poller process its backlog, then stop it and send a fresh marker.
Alternatively, use a disposable bot with no pending updates. Advancing
`getUpdates` with a higher offset acknowledges older updates, and dropping
pending updates discards them; neither is part of this non-consuming helper.
Do not discard updates belonging to another deployment.
