"""The policy for one consumer and one connected source. Denials apply across all grants."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from api.app.models.errors import Unavailable

if TYPE_CHECKING:
    from api.app.models.messages import Message

Entry = Annotated[str, Field(min_length=1)]


class PolicyFields(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Exclusions(PolicyFields):
    operations: tuple[Entry, ...] = ()
    locations: tuple[Entry, ...] = ()
    keywords: tuple[Entry, ...] = ()


class AllowRule(PolicyFields):
    """Empty location explicitly covers every eligible scope. Empty recipient lists grant none."""

    operations: tuple[Entry, ...] = Field(min_length=1)
    location: str = Field(max_length=512)
    sender: str = Field(default="", max_length=320)
    recipients: tuple[Entry, ...] = ()
    reactions: tuple[Entry, ...] = ()
    forward_to: str = Field(default="", max_length=512)
    any_recipient: bool = False
    any_destination: bool = False

    @model_validator(mode="after")
    def consistent_destinations(self) -> AllowRule:
        if (self.any_recipient and self.recipients) or (
            self.any_destination and self.forward_to
        ):
            raise ValueError("Укажите конкретных получателей или выберите всех.")
        return self


class PolicyDraft(PolicyFields):
    rules: tuple[AllowRule, ...] = ()
    exclusions: Exclusions = Exclusions()

    def summary(
        self,
        operations: dict[str, str],
        locations: dict[str, str],
        recipient_actions: list[str],
        destination_actions: list[str],
    ) -> list[str]:
        lines = []
        denied = self.exclusions
        if denied.operations:
            lines.append(
                "Запрещённые действия — "
                + ", ".join(operations.get(op, op) for op in denied.operations)
            )
        if denied.locations:
            lines.append(
                "Закрытые папки или чаты — "
                + ", ".join(
                    locations.get(native, native) for native in denied.locations
                )
            )
        if denied.keywords:
            lines.append(
                "Скрывать сообщения с текстом — "
                + ", ".join(f"«{word}»" for word in denied.keywords)
            )
        for rule in self.rules:
            actions = [
                operations.get(op, op)
                for op in rule.operations
                if op not in denied.operations
            ]
            if not actions or rule.location in denied.locations:
                continue
            scope = (
                locations.get(rule.location, rule.location)
                if rule.location
                else "Все доступные папки или чаты"
            )
            conditions = [scope, ", ".join(actions)]
            if rule.sender:
                conditions.append("только от " + rule.sender)
            if rule.any_recipient:
                conditions.append("любые почтовые адресаты")
            elif rule.recipients:
                conditions.append("адресаты " + ", ".join(rule.recipients))
            elif not set(rule.operations).isdisjoint(recipient_actions):
                conditions.append("почтовые адресаты не разрешены")
            if rule.any_destination:
                conditions.append("любая доступная область назначения")
            elif rule.forward_to:
                conditions.append(
                    "назначение — " + locations.get(rule.forward_to, rule.forward_to)
                )
            elif not set(rule.operations).isdisjoint(destination_actions):
                conditions.append("нет разрешённых назначений")
            if rule.reactions:
                conditions.append("реакции " + ", ".join(rule.reactions))
            lines.append(" · ".join(conditions))
        granted = {op for rule in self.rules for op in rule.operations}
        omitted = operations.keys() - granted - set(denied.operations)
        if not self.rules:
            lines.append("Доступ закрыт ко всем действиям и уведомлениям.")
        elif omitted:
            lines.append(
                "Без разрешения — "
                + ", ".join(operations[op] for op in sorted(omitted))
            )
        return lines


@dataclass(frozen=True)
class CommandScope:
    """Effective addresses and destinations which must all fit one owner grant."""

    location: str | None = None
    recipients: frozenset[str] = frozenset()
    forward_to: str | None = None
    reaction: str | None = None


class AccessPolicy(Protocol):
    """All matching rules must independently cover the complete operation and resolved target."""

    source_id: UUID
    consumer_id: UUID

    @property
    def needs_text(self) -> bool: ...

    def permits_location(self, native: str) -> bool: ...

    def rules_for(self, operation: str) -> tuple[AllowRule, ...]: ...

    def authorize(
        self, operation: str, scope: CommandScope, message: Message | None = None
    ) -> tuple[AllowRule, ...]: ...


class ConsumerPolicy:
    def __init__(
        self,
        consumer_id: UUID,
        source_id: UUID,
        draft: PolicyDraft,
        location_key: Callable[[str], str],
    ) -> None:
        self.consumer_id = consumer_id
        self.source_id = source_id
        self._rules = draft.rules
        exclusions = draft.exclusions
        self._location_key = location_key
        self._denied_locations = frozenset(
            location_key(location) for location in exclusions.locations
        )
        self._denied_operations = frozenset(exclusions.operations)
        self._keywords = tuple(word.casefold() for word in exclusions.keywords)

    @property
    def needs_text(self) -> bool:
        return bool(self._keywords)

    def permits_location(self, native: str) -> bool:
        return self._location_key(native) not in self._denied_locations

    def rules_for(self, operation: str) -> tuple[AllowRule, ...]:
        if operation in self._denied_operations:
            return ()
        return tuple(
            rule
            for rule in self._rules
            if operation in rule.operations
            and (not rule.location or self.permits_location(rule.location))
        )

    def authorize(
        self, operation: str, scope: CommandScope, message: Message | None = None
    ) -> tuple[AllowRule, ...]:
        if any(
            place is not None and not self.permits_location(place)
            for place in (scope.location, scope.forward_to)
        ):
            raise Unavailable()
        if message is not None:
            if not message.locations or not all(
                self.permits_location(place) for place in message.locations
            ):
                raise Unavailable()
            if self.needs_text:
                if message.inspection_text is None:
                    raise Unavailable()
                for text in (message.subject, message.body, *message.inspection_text):
                    folded = text.casefold()
                    if any(word in folded for word in self._keywords):
                        raise Unavailable()
        matched = []
        for rule in self.rules_for(operation):
            if rule.location and scope.location and rule.location != scope.location:
                continue
            if (
                message is not None
                and rule.location
                and rule.location not in message.locations
            ):
                continue
            if rule.sender and (message is None or rule.sender != message.sender):
                continue
            if (
                scope.reaction
                and rule.reactions
                and scope.reaction not in rule.reactions
            ):
                continue
            if (
                scope.forward_to
                and not rule.any_destination
                and rule.forward_to != scope.forward_to
            ):
                continue
            if not rule.any_recipient and not scope.recipients.issubset(
                rule.recipients
            ):
                continue
            matched.append(rule)
        if not matched:
            raise Unavailable()
        return tuple(matched)
