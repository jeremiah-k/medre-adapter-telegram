# Bridge configuration examples

This directory holds ready-to-use route templates that pair the Telegram
adapter with other MEDRE transports. Each file is a complete
configuration: copy it into a private working directory, replace the
placeholder hosts, rooms, chats, and IDs with your own values, supply
the credentials each adapter expects, and check the result before
starting MEDRE:

```sh
medre config check --config <copied-example>.yaml
medre routes plan --config <copied-example>.yaml
medre run --config <copied-example>.yaml
```

No template contains secrets or tokens. The Telegram bot token reaches
the adapter through the `MEDRE_ADAPTER__TELEGRAM_BRIDGE__BOT_TOKEN`
environment override, and other adapters take their credentials through
their own environment overrides or setup commands; see the
[Telegram setup guide](../docs/setup.md) and each partner adapter's
guide linked below.

Every route in every template is bidirectional, and each pair of
adapters in a file gets its own route, so any two transports in one file
can talk to each other.

## Choosing a template

Start from a two-adapter pairing that matches the transport on the other
end, or from a multi-adapter file when one runtime serves several
conversations at once.

### Mesh and off-grid transports

| Example                                              | Adapters              | Purpose                                                |
| ---------------------------------------------------- | --------------------- | ------------------------------------------------------ |
| [meshtastic-telegram.yaml](meshtastic-telegram.yaml) | Meshtastic + Telegram | Carry a Meshtastic radio channel into a Telegram chat. |
| [meshcore-telegram.yaml](meshcore-telegram.yaml)     | MeshCore + Telegram   | Carry a MeshCore radio channel into a Telegram chat.   |
| [bitchat-telegram.yaml](bitchat-telegram.yaml)       | Bitchat + Telegram    | Carry a Bitchat room into a Telegram chat.             |
| [lxmf-telegram.yaml](lxmf-telegram.yaml)             | LXMF + Telegram       | Carry an LXMF destination into a Telegram chat.        |

### Privacy-focused chat transports

| Example                                      | Adapters          | Purpose                                                     |
| -------------------------------------------- | ----------------- | ----------------------------------------------------------- |
| [matrix-telegram.yaml](matrix-telegram.yaml) | Matrix + Telegram | Pair a Matrix room with a Telegram chat (unencrypted room). |
| [xmpp-telegram.yaml](xmpp-telegram.yaml)     | XMPP + Telegram   | Pair an XMPP conference room with a Telegram chat.          |

### Multi-adapter reference configurations

| Example                                                                                              | Adapters                                            | Purpose                                                       |
| ---------------------------------------------------------------------------------------------------- | --------------------------------------------------- | ------------------------------------------------------------- |
| [meshtastic-meshcore-telegram.yaml](meshtastic-meshcore-telegram.yaml)                               | Meshtastic + MeshCore + Telegram                    | Bridge two radio networks and a Telegram chat in one runtime. |
| [meshtastic-meshcore-bitchat-telegram.yaml](meshtastic-meshcore-bitchat-telegram.yaml)               | Meshtastic + MeshCore + Bitchat + Telegram          | Bridge two radio networks, Bitchat, and a Telegram chat.      |
| [matrix-meshtastic-meshcore-bitchat-telegram.yaml](matrix-meshtastic-meshcore-bitchat-telegram.yaml) | Matrix + Meshtastic + MeshCore + Bitchat + Telegram | Five transports, ten routes, every pair bridged.              |
| [meshtastic-meshcore-bitchat-lxmf-telegram.yaml](meshtastic-meshcore-bitchat-lxmf-telegram.yaml)     | Meshtastic + MeshCore + Bitchat + LXMF + Telegram   | Five transports, ten routes, every pair bridged.              |

## Template notes

**Bitchat.** The Bitchat adapter currently runs through a temporary
LitChat 0.2.0 headless backend, invoked through `backend_command` in the
`nearby` instance, on a Linux host with BlueZ. Bitchat support is in
development; adjust the backend command to match your installation.

**Matrix.** The Matrix templates set `encryption_mode: plaintext` for
simplicity. For encrypted rooms, follow the
[Matrix adapter setup guide](https://github.com/jeremiah-k/medre-adapter-matrix/blob/main/docs/setup.md)
and use `e2ee_required` instead of `plaintext`.

## Related documentation

- [MEDRE Telegram adapter](../README.md) — overview and install steps.
- [Telegram setup guide](../docs/setup.md) — bot creation, chat
  addresses, and the guided two-adapter flow.
- Partner adapters:
  [Matrix](https://github.com/jeremiah-k/medre-adapter-matrix),
  [Meshtastic](https://github.com/jeremiah-k/medre-adapter-meshtastic),
  [MeshCore](https://github.com/jeremiah-k/medre-adapter-meshcore),
  [Bitchat](https://github.com/jeremiah-k/medre-adapter-bitchat),
  [LXMF](https://github.com/jeremiah-k/medre-adapter-lxmf),
  [XMPP](https://github.com/jeremiah-k/medre-adapter-xmpp).
