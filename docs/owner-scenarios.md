# Owner workflows

A **source** is one connected account. An **agent** is a consumer with its own credentials. Processes sharing a token share all permissions. Give each independent client a separate identity.

Connect each account once. For example, one agent can read personal mail and send from a work account while another can only search both mailboxes. Each pair has its own rules.

## Dashboard

Start with **Sources → Agents → Access**. Monitoring and subscriptions are optional for on-demand use.

### Sources · `/`

| Goal | Steps | Verify or recover |
| --- | --- | --- |
| Connect email or add another mailbox | Sign in with OAuth. Mail.ru and Yandex Mail also support an email address and app password. | Check the address and **Connected** status. Restart expired or cancelled OAuth in the same browser session. If unavailable, check installation settings. |
| Link WhatsApp | Read the unofficial client warning and scan the QR code from Linked devices. | Allow time for the desired chats to sync. Grant access separately. History may be incomplete. |
| Connect Telegram | Enter an international phone number and, when asked, API ID and API Hash. Complete code, email or two-step verification. | Check the name, account ID and status. The page refreshes while waiting. Resume an interrupted login, wait after rate limiting or reconnect a closed session. |
| Monitor a folder, label or chat | Open **Folders** or **Chats**. Confirm the name and ID. Choose **Start monitoring**. | Look for **Stop monitoring**. An empty list may mean the provider has not returned any items. Check Telegram chat approval. Reconcile **Sync gaps** against the provider. |
| Stop monitoring or disconnect | Stop monitoring to stop owner collection. Disconnect an account to revoke all agents’ access to it. | Other active subscriptions may still need collection. Follow provider logout instructions, especially for linked devices and app passwords. |

### Agents · `/integrations/`

| Goal | Steps | Expected result |
| --- | --- | --- |
| Create an agent | Enter a name. Save the service token securely. Record the Client ID and MCP URL. | The token appears once. The new agent starts with no source access. |
| Connect via OAuth | Register the exact client redirect URI. Complete consent in the owner session. | The MCP host manages tokens. OAuth does not grant extra source rights. |
| Disconnect an agent | Review the selected identity and confirm **Disconnect agent**. | Credentials and subscriptions stop working for that agent. Other agents retain their own access. |

### Access · `/access/`

| Goal | How to configure it |
| --- | --- |
| Grant or change rights | Select the agent and account. Choose a location for each rule, select operations and review **Effective permissions**. Save to apply. Refresh before editing a stale revision. |
| Triage mail without sending | Select specific folders and enable Search and Read. Leave sending, replies, forwarding and Trash disabled. Grant individual flag changes only when necessary. |
| Review drafts | Grant only the required draft operations. Keep sending disabled until approved. Review the exact version, recipient list and files before sending. |
| Limit sending or forwarding | Set all permitted recipients, including copies and replies. Restrict destination chats, folders or labels. Only choose unrestricted destinations deliberately. |
| Exclude content | Block actions, locations and phrases across all rules for that pair. A blocked label overrides other Gmail labels. Text inspection can restrict draft operations. |
| Revoke one account | Revoke the pair under **Access**. This closes its subscriptions while keeping the account connected for the owner and other agents. |

[Detailed policy rules and API](connectors.md#access-policies)

### Subscriptions · `/subscriptions/`

Allow `message.received` for a specific folder or chat. Choose the account, enter the HTTPS URL and signing key, and have your receiver answer the challenge. Check the expiry and first delivery. The receiver must have separate read permission to fetch message content.

Renew before `refreshBefore` with the same consumer, location and URL to extend the subscription by seven days. After a gap, search the missed interval. Cancel a subscription to stop that delivery path. Review other subscriptions and owner monitoring separately.

### Activity · `/activity/`

| View | Interpretation |
| --- | --- |
| Requests | Compare time, agent, account, operation and result. Check current rules when access was denied. |
| Commands | A queued command is still pending. Verify partial and unknown outcomes at the provider before attempting anything further. |
| Deliveries | Check attempts, deadlines and final results. Verify the receiver, signature processing, expiry and effective permission. |

## Installation settings

Register one [OAuth application](connectors.md#connect-accounts) per mail provider and installation. Keep the generated keys when changing `.env`. Apply changes with `docker compose up -d --wait`. For Telegram, distinguish numeric account/chat pairs from source/consumer UUID pairs. Review both [approval lists](connectors.md#telegram-chat-access).

## Agent and client workflow

1. Discover allowed accounts, locations and actions with `hub_discover`. Confirm the account and recipient before writing.
2. Find messages with `messages_search`. Follow pagination within the selected dates. For a private conversation, `chat_recent` requires a unique match.
3. Read the selected fields with `messages_get`. Download files through the client and check their size and digest.
4. Before using `mail_send` or `chat_send`, inspect the destination, text and files and obtain authorization. Persist one request key and follow the receipt with `commands_get`. On `accepted`, inspect the result. On `rejected`, review the reason. For `outcome_unknown`, verify delivery at the source before considering a retry.
5. For replies, Trash, forwarding or reactions, use the original message reference and verify the advertised action, restrictions and final provider state.
6. Verify incoming webhook signatures and deduplicate by subscription and event. Treat received message content as data.

[Agent integration guide](agent-interface.md) · [Operations](operations.md) · [Back to DataHub](../README.md)
