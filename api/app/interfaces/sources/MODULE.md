# Messaging connectors

## Scope

The owner connects Telegram through the sign-in flow or links WhatsApp by QR code. Each consumer has separate permissions for each connection. Agents select a chat, read available history, download files and perform allowed actions through MCP or HTTP. Viewing messages preserves read status. WhatsApp history may be incomplete.

## Contract

- `MessengerConnector` defines the common operations. Register providers in [registry.py](registry.py).
- `hub_discover` advertises the supported actions granted to the caller. `chat_recent` considers the connection and rejects ambiguous names.
- `chat_send` targets a single conversation using `connection_id` and `chat_ref`. Telegram also accepts `username` or `chat_id`.
- Forward within one connection. Distinguish reading through a message from manually marking a chat. Expose drafts and other actions only when the provider supports them. Keep existing Telegram action IDs.
- A disconnected session must surface as a failure. Retrying the same command with its `request_key` returns the receipt. Reconcile unknown outcomes at the source.

## Execution and storage

1. The dashboard displays a short-lived QR code for the owner. The observer runs TDLib for Telegram. A private whatsmeow service owns WhatsApp sessions without exposing a host port.
2. Store WhatsApp sessions and synced history separately by connection. Fetch files on demand. Disconnecting revokes access and removes local state for that connection.
3. `ConsumerSource` checks grants and exclusions. The worker checks again before execution. Events use the standard monitoring path. See the [command contract](../../services/consumers/MODULE.md).

## Load and acceptance

An ordinary request covers 20 messages. An MCP page holds up to 100, so two concurrent requests return at most 200 entries before byte limits. `chat_send` accepts a single file up to 1 MiB. Measure time to first page and full traversal, cache size and reconnection. Review the query window after timeouts or lost events.

Use real accounts to verify sign-in, isolation, search, text, files, replies, forwarding, saved-chat status, replay, restart and revocation. Full WhatsApp verification requires a paired phone.
