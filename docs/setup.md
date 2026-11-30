# Set up a Telegram route

1. Create a bot with [BotFather](https://t.me/BotFather). For a private chat,
   open the chat and send the bot a message. For groups, add the bot and
   configure its [privacy mode](https://core.telegram.org/bots/features#privacy-mode)
   so it can see ordinary messages.
2. [Find the numeric chat ID](#find-a-chat-or-topic-id). Keep the leading minus sign on group and
   supergroup IDs. For an existing forum topic, use `CHAT_ID/TOPIC_ID` such
   as `"-1001234567890/42"`. Each listed address is exact. List each forum
   topic you want MEDRE to use.
3. Install the adapters in the MEDRE environment. Copy
   [the example route](../examples/matrix-telegram.yaml) to a private working
   directory. Replace the Telegram address in both places, and the Matrix
   server, user and room values. Invite the Matrix account to the test room.

   ```sh
   python -m pip install medre-adapter-telegram medre-adapter-matrix
   ```

4. Set `MEDRE_ADAPTER__TELEGRAM_BRIDGE__BOT_TOKEN` and
   `MEDRE_ADAPTER__MATRIX_BRIDGE__ACCESS_TOKEN` in the process environment.
   Set `MEDRE_ADAPTER__MATRIX_BRIDGE__DEVICE_ID` to the Matrix device ID that
   came from the same login as the access token. The middle part of each
   variable matches the adapter name in the example. Keep credentials in a
   private environment or service credential file.
5. From that directory, check and start the route.

   ```sh
   export MEDRE_HOME="$PWD/medre-state"
   medre adapters check --config matrix-telegram.yaml
   medre config check --config matrix-telegram.yaml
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

from aiogram import Bot


async def main():
    async with Bot(os.environ["MEDRE_ADAPTER__TELEGRAM_BRIDGE__BOT_TOKEN"]) as bot:
        updates = await bot.get_updates(
            timeout=10, request_timeout=15, allowed_updates=["message"]
        )
        for update in updates:
            message = update.message
            if message is None or message.text != "medre address":
                continue
            if message.is_topic_message and message.message_thread_id is not None:
                print(f"{message.chat.id}/{message.message_thread_id}")
            else:
                print(message.chat.id)


try:
    asyncio.run(main())
except Exception:
    raise SystemExit("Could not read updates. Check the bot token, webhook and poller.") from None
PYTHON
```

The command prints matching addresses and leaves the updates unconfirmed.
