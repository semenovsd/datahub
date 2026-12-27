# Operating DataHub

[Local installation](installation.md) · [Providers](connectors.md) · [Architecture](architecture.md) · [Troubleshooting](#troubleshooting)

Run commands from the [Compose project](../compose.yaml) root. Use one `.env` per installation. [local_config.py](../deploy/local_config.py) creates the file exclusively and preserves existing secrets.

## Choose a deployment

| Client | Connection |
| --- | --- |
| On the same computer | Dashboard at `http://localhost:8780` and MCP at `http://localhost:8780/mcp`. |
| On a separate server or in the cloud | Use a reachable HTTPS domain. A client resolves localhost to its own machine. |
| Receiving background events | Provide an HTTPS handler reachable from DataHub. On-demand reads work without a handler. |

The generator sets `TLS_MODE=local`, `PUBLIC_URL=http://localhost:8780` and `HTTP_BIND=127.0.0.1:8780`. Local nginx serves HTTP only. When changing ports, update the public URL, binding and callbacks together. Host and Origin validation uses the configured origin.

## Public HTTPS

For a fresh deployment, run `python3 deploy/local_config.py` once. Replace the following settings in `.env` before startup. Keep the generated credentials and use your own domain and contact address.

```dotenv
PUBLIC_URL=https://hub.example.org
DOMAIN=hub.example.org
ACME_EMAIL=admin@example.org
TLS_MODE=acme
COMPOSE_PROFILES=tls
HTTP_BIND=0.0.0.0:80
HTTPS_BIND=0.0.0.0:443
```

1. Point DNS at the server. Open ports 80 and 443. Use an HTTPS origin with no path or explicit port for `PUBLIC_URL`.
2. Update [provider callbacks](connectors.md#connect-accounts), client OAuth resources and host URLs. Use the same origin for the download client’s `DATAHUB_URL`.
3. Run `docker compose up -d --build --wait`. During initial issuance, nginx serves the HTTP-01 challenge. Other requests may return 503 until the certificate arrives.
4. The [Certbot entrypoint](../certbot/entrypoint.sh) uses `certonly --webroot --keep-until-expiring`. It checks again after 12 hours on success or five minutes on failure. [nginx](../nginx/entrypoint.sh) checks for new certificate versions every 15 seconds, validates its configuration and reloads it.

## Configuration and data

| Setting or volume | Purpose |
| --- | --- |
| `CHANNEL_KEY` | Encrypts source credentials, subscription secrets, command arguments and internal data. Losing it makes encrypted records unreadable. |
| `DJANGO_SECRET_KEY` | Django signing and session checks. |
| `POSTGRES_PASSWORD`, `BROKER_PASSWORD` | Internal credentials. Editing `.env` alone does not rotate passwords in initialized stores. |
| Mail and Telegram | See [provider settings](connectors.md#connect-accounts) and [approved chats](connectors.md#telegram-chat-access). |
| `PRIVATE_WEBHOOK_ADDRESSES` | Optional JSON object mapping an exact trusted HTTPS URL to a fixed IP. Defaults to public addresses. Uses port 443 and verifies the certificate without following redirects. |
| `postgres_data`, `queue` | Durable PostgreSQL records and RabbitMQ state. |
| `tdlib` | Telegram sessions and file cache. Restoring a session requires matching connection data and this volume. |
| `whatsapp_data` | Linked device secrets and synced history per connection. Only WhatsApp mounts it. Protect the disk and backups. `CHANNEL_KEY` does not encrypt the SQLite history. |
| `whatsapp_rpc` | Local service socket. Exclude it from backups. |
| `acme`, `tls`, `webroot`, `static` | Certbot state, certificates and keys, challenge files and Django static assets. |

Keep service tokens on the client. `DATAHUB_TOKEN` belongs to the [download client](../deploy/download_attachment.py). An API container environment variable cannot configure an agent host.

WhatsApp needs no extra settings. `docker compose -f compose.yaml build whatsapp api worker observer scheduler frontend` builds images only. Start `whatsapp` with the full stack. The first request opens the persisted session. Only one whatsmeow process may own a device volume at a time.

## Upgrade

Make a consistent backup before schema changes. Preserve `.env`. Apply configuration changes with `docker compose up -d`. Rebuild after code changes.

```sh
docker compose up -d --build --wait
docker compose ps
docker compose logs --since 10m --tail 100 backend api frontend observer worker scheduler nginx
```

Container status reports process readiness. Use the [complete workflow](#functional-acceptance) for functional acceptance. `docker compose stop` preserves the volumes. Keep them during upgrades.

### Schema changes

[Django models](../backend) define the schema. SQLAlchemy reads the [generated mapping](../api/app/models/db/generated.py). In a separate development installation, create the migration, apply it on backend startup and regenerate the mapping.

```sh
docker compose run --rm --build --user "$(id -u):$(id -g)" -v "$PWD/backend:/app/backend" backend python -m backend.manage makemigrations
docker compose up -d --build --wait backend
./backend/tools/schema.sh
./backend/tools/schema.sh --check
```

Review and commit the migration together with `api/app/models/db/generated.py`. Rebuild affected services. Compare migrations and generated classes with a fresh database schema.

## Schedule and retention

[Celery Beat](../scheduler/beat.py) queues work for the [worker](../worker/tasks.py). Provider delays and queue time affect actual delivery.

| Interval | Work |
| --- | --- |
| 5 seconds | Queue pending commands and deliveries. Recover stalled work. |
| 45 seconds | Reconcile monitored locations and subscriptions. |
| 1 hour | Maintain Gmail watches. |
| 24 hours | Remove old events and audit entries, expired subscription secrets and stale command arguments. |

Daily cleanup removes audit entries and events older than 30 days, including associated deliveries. Commands in `pending` or `queued` for more than a day expire and lose their arguments. Renew seven-day subscriptions before `refreshBefore`.

## Backup and recovery

Protect PostgreSQL, TDLib, WhatsApp and configuration backups. Keep a copy of the decryption key separately. An old snapshot can restore revoked grants and commands already executed.

Restore in isolation. Keep client services, the observer, workers and scheduler stopped. Keep old queues away from live workers. First restore PostgreSQL and the matching secrets. For an older snapshot, run [quarantine](../backend/operations/management/commands/quarantine_restore.py) before allowing network access.

```sh
docker compose run --rm --no-deps backend python -m backend.manage quarantine_restore --revoke-restored-grants
```

**This disaster recovery command disables restored consumers**, deletes issued OAuth credentials, closes subscriptions and cancels pending deliveries. Waiting commands become `denied`. Executing commands become `outcome_unknown`. Start services, verify accounts, issue new access and recreate subscriptions. Check uncertain sends at the source.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| WhatsApp unavailable | Check `whatsapp`, its shared socket and Linked devices on the phone. Create a new connection after logout. The worker retries cleanup during collection. End any remaining session on the phone. |
| Dashboard works but the agent cannot see a source | Check the consumer, connection and permissions for that pair. For Telegram check both approval lists and identifier types. |
| Download returns 401 while MCP works | Use a service token for `/v1`. OAuth-only clients can retrieve chunks through `messages_get`. |
| Reference returns 404 | Verify the object, connection and `messages_get` grant. A missing record and an inaccessible target may look identical. |
| Cursor or revision conflict | Refresh the policy before saving or restart search on the first page. A `request_key` conflict means different arguments used that key. |
| 413 or truncated output | Mail has a 40 MiB read limit. Request fewer fields or raise `max_bytes` for an oversized record. If the client truncates output, reduce the budget and repeat the page. |
| Download returns 502, 503 or 504 | Check the provider, Telegram observer and API temporary storage. nginx waits up to 180 seconds between upstream reads. DataHub prepares the file before sending headers. |
| Command stays pending | Inspect `commands_get` and the `scheduler`, `worker` and `rabbitmq` services. Never automatically repeat an `outcome_unknown` action. |
| No notifications | Verify `message.received`, scope, expiry, callback challenge and Activity. After `sync_gap` search the missing period directly. |

## Functional acceptance

Use dedicated real accounts or fully generated data in live services. Start at owner registration, connect the sources and use actual clients with the permissions granted.

1. Give two consumers different rights on one source. Compare catalogs, search, exclusions and complete reads with known messages.
2. Traverse all list and content pages. Download files through the host, compare size and SHA-256, and handle host truncation by resuming from the last intact page.
3. With approved recipients, send and reply. Check receipts and provider state. Replay a key and verify there are no duplicates.
4. Use dedicated messages to create, page through, edit and send a draft with an attachment. Cover stale revisions, authorized forwarding, actual file bytes, flags and both read states. For a batch, use verified references from a single mailbox. Compare `outcomes` with actual state. Delete a separate disposable draft.
5. In a dedicated chat without an existing draft, create, edit, send and clear drafts. Edit and forward your own message, retrieve a file and restore its manual status. Revoke temporary grants and compare catalogs before and after.
6. Subscribe, receive a real provider event, verify its signature and read the referenced message. Revoke access and confirm the second consumer retains only its own rights.
7. For public deployments repeat the workflow through the real TLS domain with registered callbacks. Document every step that lacked a suitable environment.
