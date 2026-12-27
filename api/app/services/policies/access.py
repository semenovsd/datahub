"""Consumer-facing source operations. Only this boundary dispatches consumer requests to providers."""

from collections.abc import Awaitable, Callable, Collection, Iterator
from contextlib import AbstractContextManager
from dataclasses import replace
from functools import partial
from typing import Self
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from api.app.interfaces.sources.connector import Action
from api.app.interfaces.sources.families import (
    SEARCH,
    SEND_CHAT,
    MessageConnector,
    MessengerConnector,
    SearchSummary,
)
from api.app.interfaces.sources.registry import connector_type
from api.app.models.contracts import Fields, Search
from api.app.models.db.generated import Command, Consumer, Source
from api.app.models.db.policies import load_policy, remember_locations
from api.app.models.errors import HubError, ProviderRejected, Unavailable
from api.app.models.messages import Message
from api.app.models.policies import (
    AllowRule,
    CommandScope,
    ConsumerPolicy,
)


class ConsumerSource:
    def __init__(
        self,
        db: AsyncSession,
        consumer: Consumer,
        source: Source,
        policy: ConsumerPolicy,
        needs_catalog: bool,
    ) -> None:
        self.db = db
        self.consumer = consumer
        self.channel = source
        self.policy = policy
        self._provider = connector_type(source.provider)(source, policy=policy)
        self._locations: dict[str, str] = {}
        self._needs_catalog = needs_catalog
        self._expanded: dict[str, tuple[AllowRule, ...]] = {}

    @classmethod
    async def load(cls, db: AsyncSession, consumer: Consumer, source: Source) -> Self:
        """Read current grants without enumerating remote objects."""
        draft = await load_policy(db, consumer.id, source.id)
        provider = connector_type(source.provider)
        access = cls(
            db,
            consumer,
            source,
            ConsumerPolicy(consumer.id, source.id, draft, provider.policy_location_key),
            needs_catalog=any(
                not rule.location or rule.any_destination for rule in draft.rules
            ),
        )
        await access.check_current()
        return access

    @classmethod
    async def bind(
        cls,
        db: AsyncSession,
        consumer: Consumer,
        source: Source,
        *,
        location: str | None = None,
        message: str | None = None,
    ) -> Self:
        """Expand wildcard grants only over the scope needed by this operation."""
        access = await cls.load(db, consumer, source)
        if message is not None:
            location = access._messages.message_location(message)
        await access.resolve_locations(location)
        return access

    async def resolve_locations(
        self, location: str | None, *, require_labels: bool = False
    ) -> None:
        """Resolve the scopes once, inside a provider search session when present."""
        if location is not None:
            if not self.allows_location(location):
                raise Unavailable()
            self._locations = {location: ""}
        elif self.channel.status in ("ready", "sync_gap") and (
            self._needs_catalog or require_labels
        ):
            listed = await run_in_threadpool(self._provider.locations)
            self._locations = {
                native: label
                for native, label in listed.items()
                if self.allows_location(native)
            }

    def granted_actions(self) -> tuple[Action, ...]:
        """Advertise policy capabilities. Invocation also checks the concrete target."""
        return tuple(
            action
            for action in self._provider.available_actions()
            if any(
                not rule.location or self.allows_location(rule.location)
                for rule in self.policy.rules_for(
                    SEARCH.id if isinstance(action, SearchSummary) else action.id
                )
            )
        )

    def granted_action(self, operation: str) -> Action:
        for action in self.granted_actions():
            if action.id == operation:
                return action
        raise Unavailable()

    def location_label(self, location: str) -> str:
        return self._locations.get(location, "")

    def location_kind(self, location: str) -> str | None:
        if not self.location_label(location):
            return None
        return self._provider.location_kind(location)

    def search_session(self) -> AbstractContextManager[None]:
        return self._messages.search_session()

    async def index_locations(self, selected: Collection[str] | None = None) -> None:
        """Publish opaque location references when returning a catalog to the consumer."""
        await remember_locations(
            self.db,
            self.channel.id,
            {
                key: label
                for key, label in self._locations.items()
                if selected is None or key in selected
            },
        )

    async def check_current(self, command_id: UUID | None = None) -> None:
        query = (
            select(Consumer.id)
            .join(Source, Source.owner_id == Consumer.owner_id)
            .where(
                Consumer.id == self.consumer.id,
                Consumer.active,
                Consumer.revision == self.consumer.revision,
                Source.id == self.channel.id,
                Source.active,
            )
        )
        if command_id is not None:
            query = query.where(
                select(Command.id)
                .where(Command.id == command_id, Command.state == "executing")
                .exists()
            )
        if await self.db.scalar(query) is None:
            raise Unavailable()

    @property
    def history_scope(self) -> str | None:
        if isinstance(self._provider, MessengerConnector):
            return self._provider.history_scope
        return None

    def allows_location(self, location: str) -> bool:
        return self.policy.permits_location(
            location
        ) and self._provider.allows_location(location)

    def rules_for(self, operation: str) -> tuple[AllowRule, ...]:
        if self.channel.status not in ("ready", "sync_gap"):
            return ()
        if operation not in self._provider.events:
            available = {op.id: op for op in self._provider.available_actions()}
            if isinstance(available.get(operation), SearchSummary):
                operation = SEARCH.id
            if operation not in available:
                return ()
        if operation not in self._expanded:
            rules = self._expand(self.policy.rules_for(operation))
            if operation not in self._provider.events:
                action = available[operation]
                if (
                    not action.is_command
                    and action.target == "location"
                    and self.policy.needs_text
                ):
                    return ()
                rules = tuple(
                    rule
                    for rule in rules
                    if self._provider.supports_location(action, rule.location)
                )
            self._expanded[operation] = rules
        return self._expanded[operation]

    def _expand(
        self, rules: tuple[AllowRule, ...], message: Message | None = None
    ) -> tuple[AllowRule, ...]:
        locations = (
            self._locations.keys()
            if message is None
            else self._locations.keys() & message.locations
        )
        expanded = []
        for rule in rules:
            if rule.location:
                if self.allows_location(rule.location):
                    expanded.append(rule)
            else:
                expanded.extend(
                    rule.model_copy(update={"location": native}) for native in locations
                )
        return tuple(expanded)

    def destinations(self, action: Action, rules: tuple[AllowRule, ...]) -> set[str]:
        if action.grant_field != "forward_to":
            return set()
        if any(rule.any_destination for rule in rules):
            return set(self._locations)
        return {
            rule.forward_to
            for rule in rules
            if rule.forward_to and self.allows_location(rule.forward_to)
        }

    def actions(self) -> tuple[Action, ...]:
        return tuple(
            action
            for action in self._provider.available_actions()
            if self.rules_for(action.id)
        )

    def action(self, operation: str) -> Action:
        if not self.rules_for(operation):
            raise Unavailable()
        return self._provider.action(operation)

    def _authorize(
        self, operation: str, scope: CommandScope, message: Message | None = None
    ) -> tuple[AllowRule, ...]:
        if scope.forward_to and not self.allows_location(scope.forward_to):
            raise Unavailable()
        approved = self.policy.authorize(operation, scope, message)
        if (
            scope.location is not None
            and message is None
            and not any(
                rule.location == scope.location for rule in self.rules_for(operation)
            )
        ):
            raise Unavailable()
        matches = tuple(
            rule
            for rule in self._expand(approved, message)
            if (scope.location is None or scope.location == rule.location)
            and (message is None or rule.location in message.locations)
        )
        if not matches:
            raise Unavailable()
        return matches

    @property
    def _messages(self) -> MessageConnector:
        if not isinstance(self._provider, MessageConnector):
            raise Unavailable()
        return self._provider

    def _message(
        self,
        operation: str,
        native: str,
        *,
        body: bool = False,
        location: str | None = None,
        candidate: Message | None = None,
    ) -> tuple[Message, tuple[AllowRule, ...]]:
        rules = self.rules_for(operation)
        if not rules:
            raise Unavailable()
        # A restricted sender or multi-label message must pass the header checks
        # before content is downloaded, including any size-related provider errors.
        needs_body = body or self.policy.needs_text
        known = self._messages.message_location(native) if candidate is None else None
        direct = (
            needs_body
            and known is not None
            and any(rule.location == known and not rule.sender for rule in rules)
            and not self.policy.needs_text
        )
        msg = candidate or self._messages.get(native, body=direct)
        if not any(
            rule.location in msg.locations
            and (not rule.sender or rule.sender == msg.sender)
            for rule in rules
        ):
            raise Unavailable()
        if not all(self.policy.permits_location(place) for place in msg.locations):
            raise Unavailable()
        if needs_body and not direct and msg.inspection_text is None:
            try:
                msg = self._messages.get(native, body=True)
            except HubError as exc:
                if self.policy.needs_text and exc.status == 413:
                    raise Unavailable() from exc
                raise
        matched = self._authorize(operation, CommandScope(location=location), msg)
        return msg, matched

    def catalog_message(self, native: str) -> Message:
        """Keep inspection text only for the permission checks in this request."""
        return self._message("messages_get", native)[0]

    def catalog_rules(self, action: Action, message: Message) -> tuple[AllowRule, ...]:
        if action.target != "message":
            raise Unavailable()
        return self._authorize(action.id, CommandScope(), message)

    def message_rules(
        self, operation: str, native: str, *, location: str | None = None
    ) -> tuple[AllowRule, ...]:
        _, rules = self._message(operation, native, location=location)
        return rules

    def read(self, native: str, *, body: bool) -> Message:
        msg, _ = self._message("messages_get", native, body=body)
        return (
            replace(msg, inspection_text=None)
            if body
            else replace(msg, body="", attachments=(), inspection_text=None)
        )

    def _preview(self, location: str, msg: Message) -> str:
        if not msg.body or not self.rules_for("messages_get"):
            return ""
        try:
            self._authorize("messages_get", CommandScope(location=location), msg)
        except Unavailable:
            return ""
        return msg.body

    def search_page(
        self,
        location: str,
        cursor: str,
        filters: Search,
        senders: list[str],
        offset: int,
        preview: bool = False,
    ) -> tuple[list[tuple[int, Message, tuple[AllowRule, ...]]], str]:
        if not any(
            rule.location == location for rule in self.rules_for("messages_search")
        ):
            raise Unavailable()
        candidates, following = self._messages.search(
            location, cursor, filters, senders
        )
        matches = []
        for number, candidate in enumerate(candidates[offset:], start=offset):
            try:
                msg, rules = self._message(
                    "messages_search", candidate.native, candidate=candidate
                )
            except Unavailable:
                continue
            if not any(rule.location == location for rule in rules):
                continue
            text = self._preview(location, msg) if preview else ""
            matches.append(
                (
                    number,
                    replace(msg, body=text, attachments=(), inspection_text=None),
                    rules,
                )
            )
        return matches, following

    def attachment_chunks(
        self, native: str, part_id: str, offset: int = 0, limit: int | None = None
    ) -> Iterator[bytes]:
        """Authorize the parent message before resolving a provider-owned part."""
        msg, _ = self._message("messages_get", native, body=True)
        part = next((entry for entry in msg.attachments if entry.part == part_id), None)
        if part is None:
            raise Unavailable()
        return self._messages.attachment_chunks(part, offset, limit)

    def resolve_chat(self, username: str | None, chat_id: int | None) -> str:
        if (
            not isinstance(self._provider, MessengerConnector)
            or SEND_CHAT not in self.granted_actions()
        ):
            raise Unavailable()
        if chat_id is not None:
            if not self.allows_location(str(chat_id)):
                raise Unavailable()
            self.policy.authorize(SEND_CHAT.id, CommandScope(location=str(chat_id)))
        return self._provider.resolve_chat(username, chat_id)

    def prepare_command(
        self, operation: str, arguments: Fields, native: str | None
    ) -> Callable[[], Fields | None]:
        """Resolve and authorize the complete command before handing it to the worker."""
        action = self.action(operation)
        if not action.is_command:
            raise Unavailable()
        message = None
        if action.target == "message":
            if native is None:
                raise Unavailable()
            message, _ = self._message("messages_get", native, body=action.needs_body)
            scope = self._messages.message_scope(action, message, arguments)
        else:
            if action.target == "location" and "location_native" in arguments:
                # A draft handler may need to fetch recipients to produce its final scope.
                self._authorize(
                    action.id, CommandScope(location=str(arguments["location_native"]))
                )
            scope = self._provider.command_scope(action, arguments)
        rules = self._authorize(action.id, scope, message)
        location = rules[0].location
        if message is None:
            send = partial(self._provider.execute_scoped, action, location, arguments)
        else:
            send = partial(
                self._messages.execute_message, action, location, message, arguments
            )

        return send

    def prepare_batch(
        self, operation: str, arguments: Fields, entries: dict[str, str]
    ) -> Callable[[UUID], Awaitable[Fields]]:
        """Check every source and destination before issuing the first write."""
        action = self.action(operation)
        if not action.batch or not entries:
            raise Unavailable()
        groups: dict[str, dict[str, Message]] = {}
        with self.search_session():
            for ref, native in entries.items():
                message, _ = self._message("messages_get", native)
                scope = self._messages.message_scope(action, message, arguments)
                rules = self._authorize(action.id, scope, message)
                location = self._messages.batch_location(action, rules[0].location)
                groups.setdefault(location, {})[ref] = replace(
                    message, body="", attachments=(), inspection_text=None
                )
        return partial(self._execute_batch, action, groups, arguments)

    async def _execute_batch(
        self,
        action: Action,
        groups: dict[str, dict[str, Message]],
        arguments: Fields,
        command_id: UUID,
    ) -> Fields:
        # A transport failure may follow a successful STORE. Never retry the group.
        outcomes: dict[str, str] = {}
        for location, items in groups.items():
            try:
                await self.check_current(command_id)
                statuses = await run_in_threadpool(
                    self._messages.execute_batch,
                    action,
                    location,
                    list(items.values()),
                    arguments,
                )
                if statuses is not None:
                    for ref, message in items.items():
                        outcomes[ref] = statuses.get(message.native, "outcome_unknown")
                    continue
                state = "accepted"
            except Unavailable:
                state = "denied"
            except ProviderRejected:
                state = "rejected"
            except (HubError, OSError):
                state = "outcome_unknown"
            outcomes.update(dict.fromkeys(items, state))
        return {
            "processed": sum(state == "accepted" for state in outcomes.values()),
            "outcomes": outcomes,
        }

    def read_action(
        self,
        operation: str,
        arguments: Fields,
        *,
        native: str | None,
        location: str | None,
    ) -> Fields:
        action = self.action(operation)
        if action.is_command or (action.target == "message") != (native is not None):
            raise Unavailable()
        parsed = action.arguments.model_validate(arguments)
        handler = getattr(self._provider, action.method)
        if isinstance(action, SearchSummary):
            locations = {rule.location for rule in self.rules_for(SEARCH.id)}
            content = handler(locations, parsed)
        elif native is not None:
            message, _ = self._message(action.id, native)
            content = handler(message, parsed.model_dump(mode="json"))
        else:
            if self.policy.needs_text:
                raise Unavailable()
            rules = self._authorize(action.id, CommandScope(location=location))
            content = handler(rules[0].location, parsed.model_dump(mode="json"))
        return action.output.model_validate(content).model_dump(mode="json")
