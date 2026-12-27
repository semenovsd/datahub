from collections.abc import Sequence
from uuid import UUID

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from api.app.interfaces.sources.connector import Action, Connector
from api.app.interfaces.sources.families import MailConnector, SearchSummary
from api.app.interfaces.sources.registry import connector_type, owner_source
from api.app.models.contracts import EVENT
from api.app.models.db.generated import Consumer, Grant, Source, SourcePolicy
from api.app.models.db.policies import load_policy, replace_policy
from api.app.models.errors import HubError, Unavailable
from api.app.models.messages import addresses
from api.app.models.policies import (
    AllowRule,
    ConsumerPolicy,
    Exclusions,
    PolicyDraft,
    PolicyFields,
)


class PolicyEdit(PolicyFields):
    revision: int = Field(ge=1)
    policy: PolicyDraft


def operation_labels(
    actions: tuple[Action, ...], events: tuple[str, ...]
) -> dict[str, str]:
    labels = {
        action.id: action.label
        for action in actions
        if not isinstance(action, SearchSummary)
    }
    for event in events:
        labels[event] = "New message notifications" if event == EVENT else event
    return labels


async def consumer_rights(
    db: AsyncSession, consumer_id: UUID, policies: Sequence[SourcePolicy]
) -> dict[UUID, dict[str, str]]:
    """Summarize configured operations without opening provider sessions."""
    rules: dict[UUID, list[AllowRule]] = {policy.id: [] for policy in policies}
    if not rules:
        return {}
    grants = await db.execute(
        select(Grant.policy_id, Grant.operations, Grant.location).where(
            Grant.policy_id.in_(rules.keys())
        )
    )
    for row in grants:
        rules[row.policy_id].append(AllowRule.model_validate(row, from_attributes=True))

    rights = {}
    for policy in policies:
        provider = connector_type(policy.source.provider)
        draft = PolicyDraft(
            rules=tuple(rules[policy.id]),
            exclusions=Exclusions.model_validate(policy.exclusions),
        )
        bound = ConsumerPolicy(
            consumer_id, policy.source_id, draft, provider.policy_location_key
        )
        labels = operation_labels(provider.actions, provider.events)
        rights[policy.source_id] = {
            key: label for key, label in labels.items() if bound.rules_for(key)
        }
    return rights


class PolicyEditor:
    def __init__(
        self, connector: Connector, stored: PolicyDraft, locations: dict[str, str]
    ) -> None:
        self.connector = connector
        self.stored = stored
        self.locations = locations
        previous_locations = {
            scope
            for rule in self.stored.rules
            for scope in (rule.location, rule.forward_to)
            if scope
        }
        previous_locations.update(self.stored.exclusions.locations)
        self.location_choices = {
            native: f"{native} (currently unavailable)"
            for native in sorted(previous_locations - self.locations.keys())
        }
        self.location_choices.update(self.locations)
        self.operations = operation_labels(
            connector.available_actions(), connector.events
        )
        previous_operations = {
            op for rule in self.stored.rules for op in rule.operations
        }
        previous_operations.update(self.stored.exclusions.operations)
        self.operations.update(
            {
                op: f"{op} (currently unavailable)"
                for op in sorted(previous_operations - self.operations.keys())
            }
        )
        self.mail = isinstance(self.connector, MailConnector)
        self.recipients = [
            action.id
            for action in connector.actions
            if self.mail and action.requires_recipients
        ]
        self.forward = [
            action.id
            for action in connector.actions
            if action.grant_field == "forward_to"
        ]
        self.reactions = [
            action.id
            for action in connector.actions
            if action.grant_field == "reactions"
        ]

    def validate(self, draft: PolicyDraft) -> None:
        operations = set(draft.exclusions.operations)
        locations = set(draft.exclusions.locations)
        for rule in draft.rules:
            operations.update(rule.operations)
            locations.update(
                scope for scope in (rule.location, rule.forward_to) if scope
            )
            if self.mail:
                addresses(list(rule.recipients))
                if rule.sender:
                    addresses([rule.sender])
            elif rule.recipients or rule.any_recipient:
                raise HubError("This source does not support email recipients.")
            if (rule.forward_to or rule.any_destination) and not self.forward:
                raise HubError("This source does not support forwarding to a chat.")
            if rule.reactions and not self.reactions:
                raise HubError("This source does not support reactions.")
        if missing := operations - self.operations.keys():
            raise HubError(
                "Unavailable source actions — " + ", ".join(sorted(missing))
            )
        if missing := locations - self.location_choices.keys():
            raise HubError("Unavailable folders or chats — " + ", ".join(sorted(missing)))

    def event_scopes(
        self, draft: PolicyDraft, consumer_id: UUID, source_id: UUID
    ) -> list[str]:
        bound = ConsumerPolicy(
            consumer_id,
            source_id,
            draft,
            self.connector.policy_location_key,
        )
        rules = bound.rules_for(EVENT)
        return [
            native
            for native in self.locations
            if bound.permits_location(native)
            and any(not rule.location or rule.location == native for rule in rules)
        ]


async def edit_policy(
    db: AsyncSession,
    owner_id: int,
    consumer_id: UUID,
    source_id: UUID,
    edit: PolicyEdit | None,
    save: bool,
) -> dict[str, object]:
    consumer = await db.scalar(
        select(Consumer).where(
            Consumer.id == consumer_id,
            Consumer.owner_id == owner_id,
            Consumer.active,
        )
    )
    source = await db.scalar(
        select(Source).where(
            Source.id == source_id, Source.owner_id == owner_id, Source.active
        )
    )
    if consumer is None or source is None:
        raise Unavailable()
    connector = owner_source(source, owner_id)
    stored = await load_policy(db, consumer.id, source.id)
    locations = await run_in_threadpool(connector.locations)
    editor = PolicyEditor(connector, stored, locations)
    draft = edit.policy if edit else editor.stored
    revision = consumer.revision
    if edit:
        editor.validate(draft)
        revision = edit.revision
        if save:
            event_scopes = editor.event_scopes(draft, consumer_id, source_id)
            revision = await replace_policy(
                db,
                owner_id,
                consumer_id,
                source_id,
                edit.revision,
                draft,
                locations,
                event_scopes,
            )
            await db.commit()
    return {
        "revision": revision,
        "policy": draft.model_dump(mode="json"),
        "summary": draft.summary(
            editor.operations, editor.locations, editor.recipients, editor.forward
        ),
        "locations": editor.locations,
        "operations": editor.operations,
        "location_choices": editor.location_choices,
        "consumer": consumer.name,
        "source": source.name
        if source.name == source.identity
        else f"{source.name} · {source.identity}",
        "mail": editor.mail,
        "recipient_actions": editor.recipients,
        "forward": editor.forward,
        "reactions": editor.reactions,
    }
