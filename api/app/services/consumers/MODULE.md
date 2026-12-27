# Mail and messaging actions

## Scope

The owner grants operations per consumer and connection. The client chooses an action and calls DataHub through MCP or HTTP. The provider holds messages, drafts, chats and read status. Searching and reading preserve that status.

## Contract

- `hub_discover` publishes actions and target types from the `Action` registry. See [family contracts](../../interfaces/sources/families.py) and [argument models](../../models/).
- `actions_read` retrieves state. `actions_submit` accepts a target, schema version, arguments and `request_key`. `commands_get` returns state, references to created objects and per-item outcomes for batches.
- New actions require explicit grants. A reference confers no rights. One grant must cover all actual destinations. Exclusions take priority.
- Mail supports status changes, attachments, replies, forwarding, drafts, folders and labels where available. A batch affects only the listed messages. Chats separate read position from the manual unread mark.
- Check versions and recipients when editing or sending drafts. On conflict, retrieve current state.
- Distinguish rejection, partial execution and lost confirmation. Never automatically retry an unknown outcome.

## Execution

1. The catalog and API validate the schema, source and consumer-scoped references.
2. `ConsumerSource` and the policy check permissions at submission and again before execution.
3. `Command` stores the operation fingerprint and encrypted arguments. A repeated key does not enqueue another command. RabbitMQ receives the ID.
4. The worker records `executing` and calls the connector. The observer owns the TDLib session.
5. Save the result and audit entry, then clear the pending payload. Keep message text and credentials out of command results.

## Load and acceptance

Compare four emails across three folders with a peak page of 100 messages. Authorization cost scales with the number of references. Group status writes by IMAP folder or Gmail account. Track queue time, provider calls and the share of unknown outcomes. Revisit batch size as runtime approaches the recovery deadline.

The [full acceptance run](../../../../docs/operations.md#functional-acceptance) covers two consumers with different grants, the draft lifecycle, forwarding, revocation, actual status and duplicate prevention. Use `backend/tools/schema.sh --check` for schema comparison.
