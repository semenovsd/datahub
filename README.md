# DataHub

DataHub gives AI agents and applications permission to work with **Gmail, Mail.ru, Yandex Mail, Telegram and WhatsApp** through MCP or HTTP. Connect an account once, then choose which folders or chats each agent can search, what it can read and whether it can send messages.

**[Install DataHub](docs/installation.md)** · [Connect accounts](docs/connectors.md) · [Use the API](docs/agent-interface.md) · [Run a server](docs/operations.md)

DataHub is one of two products from [Memory Point Labs](https://github.com/MemoryPointLabs). DataHub controls access to connected sources. [Memory Point](https://github.com/MemoryPointLabs/memorypoint) manages long-term knowledge. You can use DataHub independently.

## Run locally

Install Docker with Compose and Python 3. Start Docker and open a terminal in the folder containing `compose.yaml`. The first build needs internet access. On Linux or macOS, run these commands for a **new** installation.

```sh
python3 deploy/local_config.py
docker compose up -d --build --wait
docker compose ps
```

On Windows use `py -3 deploy/local_config.py` for the first command. Keep the generated `.env` private and back up `CHANNEL_KEY` separately from your data. For an existing installation, keep the original `.env` and skip the generator.

1. [Create your account](http://localhost:8780/signup/). Open **Sources** and [connect a provider](docs/connectors.md#connect-accounts). Wait for **Connected**.
2. Open **Agents → Add agent**. Create an agent, then save the service token in the client’s secret store. The portal shows it once.
3. For Telegram, [approve chats](docs/connectors.md#telegram-chat-access) in the installation settings. Open **Access**, select your agent and click **Grant access** for the account. Choose a folder or chat, enable **Search** and **Read**, then **Save permissions**.
4. Configure a Streamable HTTP MCP server at `http://localhost:8780/mcp`. Have the client supply `Authorization: Bearer <service-token>`. [OAuth is also available](docs/agent-interface.md#connect-a-client).

Ask your agent to call `hub_discover({})`. Pass a returned `connection_id` as `target_ref` with `view="locations"`. Use a folder or chat `ref` as the `location` in `messages_search`. [See examples](docs/agent-interface.md#quick-start).

A local installation works for agents running on the same computer. A remote client needs a reachable [HTTPS endpoint](docs/operations.md#public-https). Only the client needs a language model. DataHub can search without a model or embeddings.

## What agents can do

| Task | How it works |
| --- | --- |
| Find an email | Filter by account, folder, date, sender or subject. Provider search can also find text in the body. |
| Check for a reply | `chat_recent` resolves one private conversation by name. `telegram.private_senders` lists people who wrote during a period. |
| Find a saved file | Look for a chat with `kind="saved"`. Request message types without text previews. |
| Read attachments | Download email attachments and supported messaging media. The client can verify the byte count and SHA-256 digest. |
| Send chat messages | [`chat_send`](docs/agent-interface.md#messaging) accepts a chat reference and text or a document up to 1 MiB with an optional caption. Telegram also accepts a username or chat ID. |
| Organize email | Change read status, set flags, move mail or forward messages with attachments. |
| Prepare a reply | [Versioned drafts](docs/agent-interface.md#mail-and-drafts) live with the provider. Review and send the agreed version if permitted. |
| Take action | Reply, send mail, move mail to Trash, forward a chat message or react. Each connection advertises its own permitted actions. |
| Receive events | Subscribe to a folder or chat. A signed webhook delivers a reference to a new message. The receiving application decides whether to start an agent. |

WhatsApp uses the unofficial whatsmeow client. Linking a device carries a risk of account restrictions. Searches cover only synced history. [Read the connection notes](docs/connectors.md#whatsapp).

## Download a file without putting Base64 into the model context

Call `messages_get` with `message_ref` and `fields=["attachments"]`. Pass the selected `download_path` to a process on the client host. With `DATAHUB_TOKEN` already loaded from a secret store, download a PDF to a new file with the following command.

```sh
python3 deploy/download_attachment.py "$download_path" ./document.pdf
```

Set `DATAHUB_URL` for a remote server. A client limited to MCP can [assemble chunks](docs/agent-interface.md#download-an-attachment). The client handles speech recognition, document extraction, prioritization and summaries.

## Notifications

On-demand reads work with monitoring and subscriptions turned off. Owner monitoring records events in DataHub. For delivery, grant `message.received`, create an [HTTPS subscription](docs/agent-interface.md#events-and-webhooks) and renew it before expiry. A stopped local agent needs a separate process to start it.

## Documentation

- **Owners** — [Installation](docs/installation.md), [everyday tasks](docs/owner-scenarios.md), [connectors and access rules](docs/connectors.md).
- **Client developers** — [MCP, HTTP, pagination, downloads and commands](docs/agent-interface.md).
- **DataHub developers** — [Architecture](docs/architecture.md) and [adding a provider](docs/connectors.md#add-a-provider).
- **Operators** — [Deployment, upgrades, troubleshooting and recovery](docs/operations.md).

## License

DataHub uses the [PolyForm Strict License 1.0.0](LICENSE). It permits personal noncommercial use. It does not grant permission to distribute copies, modify the software or create derivative works. Share a link to the official repository.

Third-party components retain their own terms. See the [RatifyPoint license](api/app/services/consumers/archive/lexical/LICENSE) and [notice](api/app/services/consumers/archive/lexical/NOTICE) for lexical search, the [Django license](api/app/services/passwords/LICENSE) for the common password list and the [font licenses](frontend/static/fonts/).
