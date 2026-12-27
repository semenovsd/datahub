# Connectors and access policies

[Home](../README.md) · [Connect accounts](#connect-accounts) · [Access policies](#access-policies) · [Agent API](agent-interface.md)

Each provider class describes a type of connection. An instance belongs to one `Source`. Two mailboxes at the same provider have separate credentials, rules and monitoring cursors. The class ID is stored in `Source.provider` and determines the OAuth callback path.

## Capabilities

| Source | Sign-in | Behavior |
| --- | --- | --- |
| [Mail.ru](../api/app/interfaces/sources/mail.py) · `mailru` | `oauth` or `app_password` | IMAP folders, search, messages and attachments. SMTP for sending and replies. Trash requires MOVE and a recognized Trash folder. |
| [Yandex Mail](../api/app/interfaces/sources/mail.py) · `yandex` | `oauth` or `app_password` | IMAP and SMTP with the same Trash requirements. Without `mail:smtp` the OAuth connection hides sending and replies. |
| [Gmail](../api/app/interfaces/sources/gmail.py) · `gmail` | `oauth` | Gmail API labels, search, reading, files, sending, replies and Trash. Checks all message labels. Mailbox history with optional Pub/Sub signals. |
| [Telegram](../api/app/interfaces/sources/telegram.py) · `telegram` | `phone` | Personal TDLib session, private chats, groups, channels, media, replies, forwarding and reactions. Requires chat approval. |
| [WhatsApp](../api/app/interfaces/sources/whatsapp.py) · `whatsapp` | `qr` | Linked device, synced chat history, attachments and messaging actions. Only the available portion of history is visible. |

The owner catalog at `GET /account/connectors/` lists methods, fields and capabilities. An agent uses `hub_discover` to see the subset it can use. `message.received` governs new-message notifications.

## Connect accounts

In **Sources**, select a provider. For OAuth the provider supplies the mailbox address. With an app password, DataHub checks the credentials over IMAP. Source credentials are stored encrypted. Generate a dedicated app password in [Mail.ru](https://help.mail.ru/mail/faq/password/external/) or [Yandex Mail](https://www.yandex.ru/support/yandex-360/customers/mail/ru/mail-clients/others).

An administrator registers a single OAuth application per provider and installation. In the paths below, replace `PUBLIC_URL` with the actual origin. Enter credentials in the local `.env` and apply them with `docker compose up -d --wait`.

### Mail.ru

Register the app for mail access in the [Mail app portal](https://o2.mail.ru/app/). Use `http://localhost:8780/connect/mailru/callback` locally or `PUBLIC_URL/connect/mailru/callback` on your domain. Set `MAILRU_CLIENT_ID` and `MAILRU_CLIENT_SECRET`. DataHub requests `openid email mail.imap offline_access`, verifies the returned email and opens IMAP with the issued token. [Mail OAuth](https://oauth.mail.ru/docs)

### Yandex Mail

Register `PUBLIC_URL/connect/yandex/callback` and request `login:email mail:imap_full mail:smtp`. Set `YANDEX_CLIENT_ID` and `YANDEX_CLIENT_SECRET`. Allow mail client access in the mailbox settings. [Yandex mail client settings](https://www.yandex.ru/support/yandex-360/customers/mail/ru/mail-clients/others)

### Gmail

Follow the [Google Cloud setup](installation.md#gmail). Enable Gmail API, choose **External** for personal accounts and create a **Web application**. Use `http://localhost:8780/connect/gmail/callback` locally. Set `GMAIL_CLIENT_ID` and `GMAIL_CLIENT_SECRET`. For each mailbox select Gmail, choose the Google account and review [gmail.modify](https://developers.google.com/workspace/gmail/api/auth/scopes). Add each address to the test users during **Testing**. [Access expires after seven days](https://support.google.com/cloud/answer/15549945) in that mode. Before production, review [Branding](https://support.google.com/cloud/answer/15549049), home page, privacy policy and terms.

Local installations use Gmail history. To accelerate cloud delivery, grant Gmail publish permission on a Pub/Sub topic. Create an authenticated push subscription to `PUBLIC_URL/hooks/gmail` and use that URL as the OIDC audience. Set full resource names in `GMAIL_PUBSUB_TOPIC` and `GMAIL_PUBSUB_SUBSCRIPTION`, and the service account email in `GMAIL_PUSH_ACCOUNT`. The worker renews `watch` and also reconciles history. [Gmail push notifications](https://developers.google.com/workspace/gmail/api/guides/push)

### Telegram chat access

Connect your phone number, then open **Sources → Chats**. In `.env` specify comma-separated pairs without spaces. The two settings use different identifiers.

| Setting | Value | Access boundary |
| --- | --- | --- |
| `TELEGRAM_APPROVED_CHATS` | `telegram_account_id/telegram_chat_id` | One Telegram chat on the given account |
| `TELEGRAM_ALL_CHATS` | `source_uuid/consumer_uuid` | All current and future chats for one DataHub connection and agent |

Obtain the source `id` from `GET /account/connections/` and the Client ID from **Agents**. Preserve the order. Empty lists block all agent chat access. Removing one broad entry preserves individually approved chats. Apply changes with `docker compose up -d`, then grant the selected operations under **Access**. Installation approval alone gives no read or send permissions. Obtain applicable participant consent and comply with [Telegram’s terms](https://telegram.org/tos/content-licensing).

Direct conversations are `kind="private"`. The owner’s Saved Messages chat is `kind="saved"`. Use the catalog `ref` as `chat_ref`. [Telegram sends](agent-interface.md#send-a-telegram-message) also accept `chat_id` or `username` under the same restrictions.

## Owner API

Use the owner’s session cookie for `/account/`. Send the installation Origin, JSON bodies and `X-CSRFToken` with the `csrftoken` cookie value for POST, PUT and DELETE. Agents use MCP or `/v1/` instead.

| Route | Contract |
| --- | --- |
| `GET /account/connectors/` | `connectors` with `id`, `label`, `family`, methods, fields and actions |
| `POST /account/connectors/{id}/connect/` | Submit `method` and the advertised string fields. Follow the browser redirect for `status=redirect` or continue with `connection_id`. |
| `GET /account/connections/` | List this owner’s connections. |
| `GET /account/connections/{uuid}/` | Inspect sign-in status and any `prompt`. Submit an answer to the continuation URL when requested. |
| `GET /account/connections/{uuid}/locations/` | List folders, labels or chats and monitoring status. |
| `POST /account/connections/{uuid}/locations/` | Use `{"location":"<key>","enabled":true}` to monitor and `false` to stop. |
| `POST /account/connections/{uuid}/disconnect/` | Revoke access. Follow any provider-specific `instruction`. |
| `GET /account/consumers/` | List agents. |
| `POST /account/consumers/` | Supply `name` and optional `redirect_uri`. HTTP 201 returns `id`, `name`, `redirect_uri`, `revision` and a one-time `service_token`. |
| `DELETE /account/consumers/{id}/` | Revoke credentials and subscriptions for that consumer. |

For example, POST `{"method":"oauth"}` to `/account/connectors/mailru/connect/`. For `app_password` also provide `address` and `password`.

### WhatsApp

Choose **WhatsApp → Show QR code** and scan it under **Linked devices → Link a device** on your phone. The unofficial [whatsmeow](https://github.com/tulir/whatsmeow) client carries a risk of account restriction or suspension.

For API setup, POST `{"method":"qr"}` to `/account/connectors/whatsapp/connect/`. While `waiting`, poll `continue_url` every two seconds. `qr_png` contains a temporary Base64 PNG. Keep the code private and out of logs and agent inputs. For `expired` or `logged_out` disconnect the old source and create a new one.

After `ready`, chats appear as synchronization progresses. Direct chats require mapping the contact ID to a phone number. DataHub skips disappearing and view-once messages, unsupported types and chats with known blocks, sharing restrictions or deletion timers. Files are fetched on demand while the provider retains them. WhatsApp downloads are limited to 40 MiB. Grant [chat actions](agent-interface.md#messaging) separately to each agent.

### Telegram sign-in

Select **Connect Telegram** and enter the number including the country code. If `TELEGRAM_API_ID` and `TELEGRAM_API_HASH` are unset, the form links to the registration page and asks for the credentials. Each source stores its selected credentials encrypted.

Read the `phone` method fields from the catalog. POST `{"method":"phone","phone":"+<international-number>","api_id":"<numeric-id>","api_hash":"<app-hash>"}` to `/account/connectors/telegram/connect/`. With a shared app, supply only `method` and `phone`.

Keep `connection_id` and `continue_url`. Poll that URL and show any `prompt` to the owner. POST `{"status":"<current-status>","answer":"<owner-response>"}` for a code, email or two-step verification. Handle `error`, refresh on HTTP 409 and verify `account` and `connection_id` at `status=ready`. Keep secrets out of logs.

The observer handles main and archived chats, routes incoming updates to the common handler, closes TDLib on normal shutdown and verifies the account via `getMe` after restart. Session files live in `tdlib`.

### Private senders

Discover `telegram.private_senders`, then call `actions_read` with that `action_id`, the connection as `target_ref`, `schema_version=1` and time-zone-aware `since` and `before` arguments. Include the start and exclude the end. `senders` contains `name` and `last_received_at` in the start time zone, newest first. People with identical names remain separate. Counts include archived private conversations with people and exclude bots, service events, Telegram notifications, calls and Saved Messages. Use `messages_search` for message details.

## Attachments

`MessageConnector.attachment_chunks` supports whole-file streams with `limit=None` and bounded chunks. The mail read limit is 40 MiB per source message. For Telegram direct downloads, request `downloadFile` once and read the file ID through [readFilePart](https://core.telegram.org/tdlib/docs/classtd_1_1td__api_1_1read_file_part.html). Voice notes use [voice](https://core.telegram.org/tdlib/docs/classtd_1_1td__api_1_1voice_note.html) and video notes use [video](https://core.telegram.org/tdlib/docs/classtd_1_1td__api_1_1video_note.html). The API prepares a temporary file, computes SHA-256 and rechecks permissions before sending headers. [Download protocol](agent-interface.md#download-an-attachment)

## Search and dates

The catalog uses normalized names for matching. A prefix can suggest chats, while `chat_recent` opens one unambiguous whole-word match. `messages_search` preserves the distinction between provider `query` and permission-filtered `keywords`. Text previews require read permission. Use `messages_get` for full content. [Word matching](agent-interface.md#search-by-words)

Filter `received_at` using inclusive `since` and exclusive `before`. Supply a UTC calendar date or an ISO 8601 timestamp with a zone, such as `2026-12-14T00:00:00+03:00`. Preserve the bounds across cursor requests. Do not infer a receipt time for a null value.

IMAP expands provider search bounds to whole days with a time-zone allowance. DataHub checks `INTERNALDATE` against the precise interval before returning permitted results. Mail.ru batches `STATUS` for up to 16 folders in one session, matching replies by folder name. Missing, repeated or erroneous replies fail the search. Verify `UIDVALIDITY` before reading. The implementation uses internal IMAPClient and imaplib interfaces. After upgrading, compare order, counts and references across full mailbox traversals with different page sizes.

## Writes and drafts

`WritableMailConnector` defines recipients, MIME and common actions. `MailDrafts` returns versioned references. Gmail uses its drafts API and the `DRAFT` label. IMAP needs one folder marked `\Drafts` and UIDPLUS for writes. To update a draft, the connector saves the new version with APPEND before deleting the old UID. If SMTP accepts a message but draft cleanup fails, the receipt reports `partial`. Check the receipt before retrying.

IMAP verifies UIDVALIDITY and applies flags by UID. Moves require MOVE and a recognized destination. Gmail changes labels and needs an explicit source label when moving. Only `Action.batch` actions support multiple messages.

The observer owns the Telegram session. It tracks confirmations, checks the selected draft version and distinguishes marking a chat from reading history. [Command lifecycle](architecture.md#commands)

## Access policies

A `Source` is one connected account or device. A `Consumer` is an agent identity with credentials. Each `SourcePolicy` is unique per consumer and source. Agents sharing a token share permissions. A new pair has no grants.

| Intent | Permission |
| --- | --- |
| Search headers or list private senders | `messages_search` in the relevant locations, including for `telegram.private_senders` |
| Read text and attachments | `messages_get`. Grant search separately for discovery. |
| Change read status | `messages_get` plus `mail.message.mark_read` or `mail.message.mark_unread`. Reading itself preserves the current status. |
| Manage drafts | Grant the required `mail.draft.*` or `telegram.draft.*` operations individually. Text exclusions block draft operations. Sending a Telegram draft also needs `chat_send`. |
| Forward mail | Grant the required read and `mail.message.forward` rights plus approved recipients. |
| Send a new message | `chat_send` or `mail_send` with allowed destinations |
| Reply or move to Trash | Grant `messages_get` with `messages_reply` or `messages_trash`. Check the effective reply address. |
| Forward in a messenger or react | Grant the relevant `<provider>.message.forward` or `<provider>.reaction.add` action plus `messages_get`. Restrict destinations or the permitted `reactions` list. |
| Receive events | `message.received`. Reading the referenced message requires `messages_get`. |

Use `/account/consumers/{consumer_id}/sources/{source_id}/policy/` in an owner session. GET returns `revision`, saved `policy`, available actions, location keys, labels and a summary. POST validates a candidate and previews the summary. PUT with the same shape replaces the policy atomically. On HTTP 409, reload the latest revision and review the changes.

Replace the example locations with actual keys from the owner catalog.

```json
{
  "revision": 1,
  "policy": {
    "rules": [{
      "location": "<inbox>",
      "operations": ["messages_search", "messages_get", "message.received"]
    }],
    "exclusions": {
      "operations": ["mail_send", "messages_reply", "messages_trash"],
      "locations": ["<broker>"],
      "keywords": ["code", "password", "passphrase"]
    }
  }
}
```

One rule must cover the entire operation, including location, sender and actual arguments. `location: ""` includes all available locations, including future ones. New action IDs need explicit grants. `recipients` limits every address including Cc, Bcc and reply addresses. `forward_to` limits chat, folder and label destinations. Use `any_recipient` or `any_destination` only for explicitly unrestricted access. Owners can allow outgoing messages without exposing history.

Exclusions override all grants for the pair. One blocked Gmail label hides a message even when another label is allowed. Case-insensitive substring checks cover subject, text versions of the email, chat text and captions. Attached files are not indexed. If required inspection text is unavailable, withhold the message.

`ConsumerSource` passes an explicit `policy` to the provider. `AccessPolicy` selects eligible rules and verifies actual targets and arguments. Only owner management and internal collection use `policy=None`. Every delivery gets its own consumer check. Return all locations and `Message.inspection_text` for inspection. `None` means inspection is unavailable. Migration `0003_source_policy` preserves previous restrictions per pair. The earlier schema cannot represent blocked locations or text exclusions, so the migration has no reverse operation.

## Add a provider

1. Reuse `Connector` and the applicable `MailConnector`, `WritableMailConnector` or `MessengerConnector` family. See [family contracts](../api/app/interfaces/sources/families.py), `ImapMailbox`, `MailRuConnector`, `YandexConnector`, `GmailConnector`, `TelegramConnector` and `WhatsAppConnector`. Implement `search`, `get` and `attachment_chunks` where applicable.
2. Choose a unique `id` of up to 16 characters, label, methods, actions and events. `ConnectionMethod` declares form fields. Check configuration in `configured`. The shared `connect` validates method and fields, then calls `open_connection`. Return a confirmed or pending `Source` or an `AuthorizationRedirect`. Handle callbacks, challenges and revocation in the connector. Encrypt credentials.
3. Declare each `Action` with its target, schema and `actions_read` or `actions_submit` handler. Define `location_arguments`, `command_scope` and `message_scope` so access checks cover actual arguments.
4. Advertise events only for an implemented `Observable`. `MessageUpdates` expands change pages into callbacks. Other families implement `baseline(location)` and `collect_updates(location, cursor, receive)`. Return a cursor and a numeric starting boundary from `baseline`. Deliver each `ChannelUpdate` through `receive`, keeping its event key stable across retries. Return the next position from `collect_updates`. Use the same callback in `background_runtime` for push updates. If history is lost, report `UpdateGap` with a recovery position.
5. Register the class in [registry.py](../api/app/interfaces/sources/registry.py). Limit `available_actions` to the actual capabilities of the connection. Check the owner and agent workflows through the complete installation.

## Updates and subscriptions

Owner monitoring and agent subscriptions can share a provider position while keeping separate start boundaries. New events pass through the delivery policy for `message.received`. Renew before `refreshBefore`. After a history gap, reconcile messages at the source. See [events and webhooks](agent-interface.md#events-and-webhooks).
