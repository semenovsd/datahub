# DataHub architecture

[Home](../README.md) · [Agent contracts](agent-interface.md) · [Connectors](connectors.md) · [Operations](operations.md)

A client host manages its model and decides when to run an agent. DataHub authorizes operations, contacts providers, executes commands and delivers events. An agent can search a connected source without a full local history import. WhatsApp searches the linked device’s synced history.

## Services and data flow

[Compose](../compose.yaml) defines the stack. Solid arrows show direct calls or storage access. Dashed arrows show scheduling and notification delivery.

```mermaid
flowchart LR
    Owner["Owner"] --> N["nginx"]
    Host["Agent host"] --> N
    N --> UI["frontend · dashboard"]
    N --> API["api · MCP and HTTP"]
    N --> Admin["backend · Django Admin"]
    UI --> DB[("PostgreSQL")]
    UI --> Mail["Mail"]
    Admin --> DB
    API --> DB
    API --> Mail
    API -.-> Q["RabbitMQ"]
    Beat["scheduler"] -.-> Q
    Obs["observer"] -.-> Q
    Q --> W["worker"]
    W -.-> Q
    W --> DB
    W --> Mail
    W -.-> Hook["Webhook receiver"]
    Obs --> DB
    Obs --> Mail
    Obs <--> TG["Telegram · TDLib"]
    UI --> WA["whatsapp · whatsmeow"]
    API --> WA
    W --> WA
    WA <--> Phone["WhatsApp"]
    WA --> Store[("whatsapp_data")]
```

| Service | Responsibility | Entry point |
| --- | --- | --- |
| `nginx` | Routing, static assets and TLS. Only nginx exposes host ports. | [Routes](../nginx/routes.conf) |
| `frontend` | FastAPI and Jinja dashboard, registration, sign-in, connections, access rules and OAuth consent. Shares Python services with the API. | [Application](../frontend/main.py) |
| `api` | Owner API, service tokens, consumer OAuth, Streamable HTTP MCP, REST and incoming signals. | [Application](../api/app/main.py) |
| `backend` | Django migrations and models, static collection and `/admin/`. | [Startup](../backend/entrypoint.sh) |
| `observer` | Long-lived TDLib clients, Telegram updates and IMAP IDLE. | [Loop](../observer/main.py) |
| `whatsapp` | whatsmeow device pairing, QR codes, synchronization and commands. Uses a Unix socket in `whatsapp_rpc`. | [Service](../whatsapp/main.go) |
| `worker` | Celery commands, collection, webhook deliveries and maintenance. | [Tasks](../worker/tasks.py) |
| `scheduler` | Periodic work via Celery Beat. | [Schedule](../scheduler/beat.py) |
| `postgres` and `rabbitmq` | PostgreSQL stores state, rights, audit and work records. RabbitMQ transports Celery tasks. | [Sessions](../api/app/models/db/session.py) · [Queue](../api/app/interfaces/queue.py) |
| `certbot` | The optional `tls` profile issues and renews certificates over HTTP-01. | [Startup](../certbot/entrypoint.sh) |

nginx reaches web processes over `frontend`. The internal `backend_net` connects services to PostgreSQL and RabbitMQ. Applications use `egress` for external calls. Only the observer mounts the `tdlib` volume for Telegram sessions. The [messaging contract](../api/app/interfaces/sources/MODULE.md) keeps authorization and receipts in Python. A separate WhatsApp process owns linked devices, chat state and synced history. Protect its volume independently of PostgreSQL.

## Data ownership

Django owns the database schema. The [generator](../backend/tools/generate_models.py) builds [SQLAlchemy mappings](../api/app/models/db/generated.py) from the applied schema. Async handlers use `sessions`. Synchronous provider calls and background processes use `provider_sessions`. [Schema changes](operations.md#schema-changes)

| Model | Stored information |
| --- | --- |
| `Owner`, `OwnerSession` | Account, browser session and transient provider sign-in state |
| `Source` | Provider, account identity, status and encrypted credentials for one connection. Uses the existing `hub_channel` table. |
| `Consumer`, `Credential` | Agent status, permission revision and hashes of service and OAuth tokens. Consumer records use `hub_integration`. |
| `SourcePolicy`, `Grant` | Exclusions and individual grants for one consumer and source |
| `LocationRef`, `MessageRef` | Mappings from DataHub UUIDs to provider-native keys. Knowing a reference grants no access. |
| `Command`, `Audit` | Request key, fingerprint, encrypted pending arguments and result. Audit records operation, time, outcome and revision. |
| `Position`, `Event` | Provider cursor, monitoring boundary and collected changes |
| `Subscription`, `Delivery` | Endpoint, expiry, encrypted signing key, delivery boundary and attempts |
| `TelegramCall` | Short-lived exchanges with the process owning the TDLib session |

DataHub fetches content on demand. References, labels, operational records, pending arguments and events remain in the database. Include the TDLib cache and WhatsApp history when assessing storage and sensitivity.

## Authentication and access

1. The owner uses a browser session with CSRF protection for changes under `/account/`. Register connections and agents separately.
2. [Authentication](../api/app/services/consumers/credentials.py) resolves an active consumer from a service token or a resource-specific OAuth token on `/mcp`. `/v1` accepts service tokens.
3. The [catalog](../api/app/models/db/catalog.py) resolves references within available owner sources. [ConsumerSource](../api/app/services/policies/access.py) loads the pair’s policy. An empty policy denies access.
4. The [policy](../api/app/models/policies.py) checks exclusions first. One grant must cover the operation, location, sender and actual recipients. Where text inspection is required, unavailable text or captions prevent disclosure. A blocked Gmail label overrides an allowed one.
5. Before returning content, check consumer and source activity and the revision. Recheck before external commands and event delivery. Revocation cannot retract bytes already returned or actions already performed.

The [editor](../api/app/services/policies/editor.py) uses optimistic revision checks. Changes invalidate old cursors. Revoking a pair closes its subscriptions. Disabling an agent invalidates its credentials. Disconnecting a source closes access for all its consumers.

## Reads and search

MCP and HTTP use common consumer services, with distinct [page formats](../api/app/services/consumers/pages.py). Blocking connector work runs in a thread pool.

- The [directory search](../api/app/services/consumers/lexical.py) builds a request-local, in-memory SQLite FTS5 index of permitted labels. NFKC normalization and case folding preserve display text. Exact labels and whole words rank ahead of substrings and BM25. See the [Apache 2.0 license](../api/app/services/consumers/archive/lexical/LICENSE) and [attribution](../api/app/services/consumers/archive/lexical/NOTICE).
- [Message search](../api/app/services/consumers/search.py) visits allowed locations. Providers handle `query`. Local `keywords` match words and phrases against fields the caller may access. Multiple permitted Gmail labels reuse one message reference. Results have no global time ordering across folders.
- A protected cursor covers position, filters, locations and permission revision. A moved provider page boundary requires a restart. Scans can pause between provider pages. A scan budget cannot bound a provider’s own response time.

### File delivery

```mermaid
sequenceDiagram
    participant H as Agent host
    participant A as API
    participant P as ConsumerSource
    participant C as Connector
    H->>A: messages_get with attachments
    A->>P: Check message
    P->>C: Read message
    C-->>P: Message and files
    P-->>A: Permitted fields
    A-->>H: Metadata and download_path
    H->>A: GET download_path with service token
    A->>P: Recheck message and part
    P->>C: attachment_chunks
    C-->>P: File chunks
    P-->>A: Authorized stream
    A->>A: Temporary file and SHA-256
    A->>P: Check permission revision
    A-->>H: Bytes, Content-Length and Content-Digest
    H->>H: Check size and digest, publish file
```

Mail decodes MIME in memory. The source message must fit the 40 MiB limit for body and attachment reads. Gmail uses the provider’s size estimate. Telegram requests `downloadFile` and reads the TDLib cache via `readFilePart` in blocks up to 1 MiB. `TelegramCall` keeps the API separate from the session directory. [Client download steps](agent-interface.md#download-an-attachment)

## Commands

[Command dispatch](../api/app/services/consumers/actions.py) validates references, checks permissions and saves encrypted arguments. For one consumer, connection and `request_key`, matching arguments return the existing receipt after authorization. Different arguments conflict.

```mermaid
stateDiagram-v2
    [*] --> pending
    pending --> queued
    queued --> pending: waiting more than two minutes
    queued --> executing
    queued --> denied
    pending --> expired
    queued --> expired
    executing --> accepted
    executing --> partial
    executing --> rejected
    executing --> denied
    executing --> outcome_unknown
```

The worker resolves the target again and commits `executing` before contacting the provider. A command stalled in that state for ten minutes becomes `outcome_unknown`. Repeating it could duplicate a write. [Client recovery](agent-interface.md#commands-and-retries)

Check every batch reference before the first write. Group IMAP changes by folder and Gmail status changes by account. Before each group, check the connection, revision and command state. Groups are independent external writes. Record confirmed, rejected and unconfirmed outcomes per reference.

For a folder or chat, workers serialize writes with a PostgreSQL transaction advisory lock keyed by `LocationRef`. Catalog updates and policy changes can still use the row. A waiting worker rechecks draft versions. Other clients do not take this lock, so a concurrent external edit is subject to provider guarantees.

Terminal commands discard pending arguments. `Command.result` holds an encrypted revision-bound receipt. If permissions have changed, return only the ID and status. Resolve created message references again on subsequent reads.

## Monitoring and delivery

The owner and subscribers can share a provider position with individual start boundaries. [Observation](../api/app/services/observation.py) records changes within active scopes and deduplicates event keys.

| Provider | Change detection |
| --- | --- |
| Mail.ru and Yandex Mail | IMAP IDLE plus periodic UID reconciliation. Check UIDVALIDITY on selection. |
| Gmail | Mailbox history. Optional Pub/Sub signals request reconciliation via `/hooks/gmail`. |
| WhatsApp | The device receives history and current messages. Scheduled collection follows monitored chats. Old history imports do not trigger notifications. |
| Telegram | The observer receives TDLib updates and periodically reconciles chat history. |

After an `UpdateGap`, DataHub records `sync_gap` and a recovery position. Search the affected time range when completeness matters.

For each `Delivery`, the [delivery worker](../api/app/services/events.py) verifies subscription, expiry, boundary and `message.received` for that message. Webhooks contain an event ID and reference. Reading needs independent permission. [Format and renewal](agent-interface.md#events-and-webhooks)
