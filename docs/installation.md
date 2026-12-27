# Install DataHub on your computer

You will have your own [dashboard](http://localhost:8780/) and an MCP endpoint for a local agent. Start with the source files. Accounts, credentials and messages belong to each installation. You can connect providers later.

## 1. Prepare your computer

- Install [Docker with Compose](https://docs.docker.com/compose/install/) and [Python 3](https://www.python.org/downloads/). On Windows or macOS, start Docker Desktop with Linux containers. On Linux, Docker Engine with the Compose plugin also works.
- On GitHub choose **Code → Download ZIP**. Extract it to a separate folder. Open a terminal where you see `compose.yaml`, `README.md` and `deploy/`.
- Allow internet access for the first build. Keep local ports `8780` and `8443` free. If you already run a Compose project named `datahub`, follow [Second installation](#second-installation) before starting.

## 2. Start the services

For a new installation, run the command for your operating system once.

| System | Command |
| --- | --- |
| Linux or macOS | `python3 deploy/local_config.py` |
| Windows PowerShell | `py -3 deploy/local_config.py` |

The [generator](../deploy/local_config.py) writes a hidden `.env` file in the project root with fresh passwords and keys. It stops with `FileExistsError` if that file already exists. Keep your existing configuration when upgrading. If a downloaded archive contains someone else’s `.env`, obtain a clean copy of the source.

Store a protected backup of `.env` separately from Docker data. DataHub needs `CHANNEL_KEY` to decrypt connections. Never share this file or paste its contents into a conversation with an agent.

In the same terminal, run both commands in order.

```sh
docker compose up -d --build --wait
docker compose ps
```

Wait for the build and database migrations. The local setup runs ten services. Those with health checks should report `healthy`. The others should stay running. Certbot runs only in the [HTTPS configuration](operations.md#public-https).

Open [Create account](http://localhost:8780/signup/) and choose a username and password for DataHub. The **Sources** page will initially be empty.

## 3. Connect an account

Choose a service under **Sources → Add source**. Mail.ru and Yandex Mail accept app passwords. Telegram needs a phone number and may ask for an API ID and API Hash. WhatsApp links by QR code. Read the [provider requirements and limitations](connectors.md#connect-accounts).

### Gmail

Create your own OAuth client. You can use it for multiple mailboxes on this installation.

1. Create or select a [Google Cloud project](https://console.cloud.google.com/) and enable the [Gmail API](https://console.cloud.google.com/apis/library/gmail.googleapis.com).
2. Configure [Google Auth Platform](https://console.cloud.google.com/auth/overview). Choose **External** for personal Gmail accounts. In **Testing**, add each address under **Audience → Test users**. For the Gmail scope used here, [test authorizations expire after seven days](https://support.google.com/cloud/answer/15549945).
3. Under [Clients](https://console.cloud.google.com/auth/clients), create a **Web application**. Add `http://localhost:8780/connect/gmail/callback` to **Authorized redirect URIs** without a trailing slash.
4. In the existing `.env`, fill in `GMAIL_CLIENT_ID=` and `GMAIL_CLIENT_SECRET=` with the values from Google. Save and run `docker compose up -d --wait`.
5. Refresh the dashboard. Choose **Gmail → Sign in with Gmail**. Sign in on Google’s site and review the requested [Gmail permissions](https://developers.google.com/workspace/gmail/api/auth/scopes). Wait for **Connected** in DataHub. Repeat this step for each additional address.

## 4. Grant agent access

1. Go to [Agents](http://localhost:8780/integrations/) → **Add agent**. Enter a name. Leave the redirect URI blank for token authentication and click **Create agent**.
2. Save the **Service token** in the client’s secret store before leaving this page. Use a different agent and token for each independent set of permissions.
3. For Telegram, first [approve the chats](connectors.md#telegram-chat-access). Under **Access**, select the agent and click **Grant access** for the account.
4. Start with one folder or chat. Select **Search** and **Read**, review the effective permissions and click **Save permissions**. Email sending needs a separate grant. Repeat for each account.
5. In the client’s MCP settings, select **Streamable HTTP**, enter `http://localhost:8780/mcp` and supply `Authorization: Bearer <token>` through its secret store. [Other authentication options](agent-interface.md#connect-a-client).

Ask the agent to list accounts using `hub_discover({})`, find a familiar message in the chosen folder or chat and open it. Compare it with the original. Reconnect MCP if the client cached the previous tool list. [Example requests](agent-interface.md#quick-start).

## Stop and restart

Run `docker compose stop` to preserve data. Restart from the same folder with `docker compose up -d --wait`. Add `--build` after updating the code. Keep Docker volumes and the original `.env` together across upgrades.

### Second installation

The default Compose project name is `datahub`. For a separate instance on the same computer use a different folder and generate a new `.env`. Before starting, set `PUBLIC_URL=http://localhost:18780`, `HTTP_BIND=127.0.0.1:18780` and `HTTPS_BIND=127.0.0.1:18443`. Use `docker compose -p datahub2` in **every** command for that instance. Use the new HTTP port for the dashboard, MCP endpoint and OAuth redirects.

## Troubleshooting

| Symptom | What to do |
| --- | --- |
| Docker unavailable | Start Docker and check that your user can access it. |
| Downloads fail during build | Check access to Docker Hub, PyPI and Go modules. Repeat the build. |
| Dashboard unavailable | Use `http://localhost:8780/`. Check `docker compose ps -a` and `docker compose logs --tail 50 nginx frontend backend api`. Redact personal data and secrets before sharing logs. |
| Google reports `redirect_uri_mismatch` | Compare scheme, host, port and path with the redirect URI in Google Cloud. |
| The agent cannot see the mailbox | Check the agent, saved rule and connection status. A client on another machine needs a [reachable HTTPS endpoint](operations.md#public-https). |

[Home](../README.md) · [Owner workflows](owner-scenarios.md) · [Backups and diagnostics](operations.md)
