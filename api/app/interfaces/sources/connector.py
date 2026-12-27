"""Contracts shared by connector families and the owner-facing connection API."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import cached_property
from typing import TYPE_CHECKING, ClassVar, Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, ValidationError

from api.app.models.connection import ConnectionFields
from api.app.models.contracts import BatchTargets, CommandReceipt, Fields, Input
from api.app.models.db.generated import Source
from api.app.models.errors import HubError, Unavailable
from api.app.models.policies import CommandScope

if TYPE_CHECKING:
    from api.app.models.policies import AccessPolicy


@dataclass(frozen=True)
class AuthorizationRedirect:
    url: str
    state: str
    verifier: str


@dataclass(frozen=True)
class ConnectionMethod:
    id: str
    label: str
    form: type[ConnectionFields]
    redirect: bool = False


class InvalidConnectionFields(HubError):
    def __init__(self, errors: dict[str, list[dict[str, str]]]) -> None:
        super().__init__("Invalid connection fields.")
        self.errors = errors


@dataclass(frozen=True)
class Challenge:
    status: str
    prompt: str = ""
    secret: bool = True
    error: str = ""
    qr_png: str = field(default="", repr=False)


@dataclass(frozen=True)
class Action:
    """One public action and the connector method implementing it."""

    id: str
    label: str
    arguments: type[Input]
    method: str
    tool: str
    target: Literal["channel", "location", "message"]
    output: type[BaseModel]
    location_arguments: tuple[str, ...] = ()
    grant_field: Literal["forward_to", "reactions"] | None = None
    requires_recipients: bool = False
    needs_body: bool = False
    batch: bool = False
    continuation: tuple[str, str] | None = None
    collection: str | None = None

    @cached_property
    def input_schema(self) -> Fields:
        schema = self.arguments.model_json_schema()
        if self.batch:
            # A command with message_refs targets the connection, never a live query.
            refs = BatchTargets.model_json_schema()["properties"]["message_refs"]
            refs["description"] = (
                "For a batch, set target_ref to connection_id. All messages must belong to one connection."
            )
            schema["properties"]["message_refs"] = refs
        return schema

    @property
    def is_command(self) -> bool:
        return self.output is CommandReceipt

    @cached_property
    def description(self) -> Fields:
        return {
            "action_id": self.id,
            "description": self.label,
            "schema_version": 1,
            "call_tool": self.tool,
            "target_type": self.target,
            "input_schema": self.input_schema,
            "output_schema": self.output.model_json_schema(),
        }


@dataclass(frozen=True)
class ChannelUpdate:
    """A source occurrence identified within a channel, event type and location."""

    channel_id: UUID
    event: str
    location: str
    native: str
    position: int
    payload: Fields = field(default_factory=dict)


UpdateSink = Callable[[ChannelUpdate], None]


class BackgroundRuntime(Protocol):
    def tick(self) -> None: ...

    def close(self) -> None:
        """Flush open source sessions on process shutdown."""
        ...


class Connector(ABC):
    """Class metadata is available before login. An instance owns one connection."""

    id: ClassVar[str]
    label: ClassVar[str]
    family: ClassVar[str]
    methods: ClassVar[tuple[ConnectionMethod, ...]]
    actions: ClassVar[tuple[Action, ...]]
    events: ClassVar[tuple[str, ...]] = ()
    registration_url: ClassVar[str | None] = None

    def __init__(self, channel: Source, *, policy: AccessPolicy | None) -> None:
        if policy is not None and channel.id != policy.source_id:
            raise Unavailable()
        self.channel = channel
        self.policy = policy

    @staticmethod
    def policy_location_key(native: str) -> str:
        """Identity that a folder or chat denial continues to cover."""
        return native

    @classmethod
    def connection_method(cls, method: str) -> ConnectionMethod:
        for choice in cls.methods:
            if choice.id == method:
                return choice
        raise HubError(f"{cls.label} does not support the {method} connection method.", 400)

    @classmethod
    @abstractmethod
    def configured(cls, method: str) -> bool: ...

    @classmethod
    def connect(
        cls, owner: int, method: str, fields: Mapping[str, str]
    ) -> Source | AuthorizationRedirect:
        choice = cls.connection_method(method)
        if not cls.configured(method):
            raise HubError(
                f"The {choice.label} connection method is not configured for {cls.label}.", 503
            )
        try:
            validated = choice.form.for_installation().model_validate(fields)
        except ValidationError as exc:
            errors: dict[str, list[dict[str, str]]] = {}
            for error in exc.errors(include_input=False, include_url=False):
                errors.setdefault(str(error["loc"][0]), []).append(
                    {"message": error["msg"], "code": error["type"]}
                )
            raise InvalidConnectionFields(errors) from None
        return cls.open_connection(owner, method, validated.model_dump(mode="json"))

    @classmethod
    @abstractmethod
    def open_connection(
        cls, owner: int, method: str, fields: Mapping[str, str]
    ) -> Source | AuthorizationRedirect:
        """Start the selected method using its validated fields."""

    @classmethod
    def complete_redirect(
        cls, owner: int, method: str, code: str, verifier: str
    ) -> Source:
        raise Unavailable()

    def challenge(self, answer: str | None = None) -> Challenge:
        if answer is not None:
            raise Unavailable()
        return Challenge(self.channel.status)

    def cleanup_credentials(self) -> str:
        """Deletion-only credential to keep until local device cleanup succeeds."""
        return ""

    @abstractmethod
    def disconnect(self) -> str:
        """Release provider access after local revocation. Return any owner instruction."""

    def available_actions(self) -> tuple[Action, ...]:
        return (
            self.actions
            if self.channel.active and self.channel.status in ("ready", "sync_gap")
            else ()
        )

    def action(self, identifier: str) -> Action:
        for action in self.available_actions():
            if action.id == identifier:
                return action
        raise Unavailable()

    def command_scope(self, action: Action, arguments: Fields) -> CommandScope:
        location = arguments.get("location_native")
        return CommandScope(location=str(location) if location is not None else None)

    def execute_scoped(
        self, action: Action, location: str, arguments: Fields
    ) -> Fields | None:
        if (
            not action.is_command
            or action.target == "message"
            or not self.allows_location(location)
        ):
            raise Unavailable()
        return getattr(self, action.method)(location, arguments)

    def supports_location(self, action: Action, location: str) -> bool:
        """Filter action targets using the current provider directory."""
        return True

    def allows_location(self, location: str) -> bool:
        return True

    def locations(self) -> dict[str, str]:
        """Named scopes available to the owner. A standalone resource is its own scope."""
        return {self.channel.identity: self.channel.name}

    def location_kind(self, native: str) -> str | None:
        """Optional classification from the current directory, without network I/O."""
        return None

    def owner_locations(self) -> dict[str, str]:
        return self.locations()

    @classmethod
    def background_runtime(cls, receive: UpdateSink) -> BackgroundRuntime | None:
        return None


class Observable(ABC):
    """Durable observation resumes from the cursor returned after successful emission."""

    @abstractmethod
    def baseline(self, location: str) -> tuple[str, int]: ...

    @abstractmethod
    def collect_updates(
        self, location: str, cursor: str, receive: UpdateSink
    ) -> str: ...


class WakeOnChange(ABC):
    @abstractmethod
    def wait_for_change(self, location: str) -> bool: ...


class UpdateGap(Exception):
    """The source invalidated the persisted cursor. An empty cursor requests a new baseline."""

    def __init__(self, cursor: str) -> None:
        self.cursor = cursor
        super().__init__("The source lost its monitoring cursor.")


class WebhookSource(ABC):
    @classmethod
    @abstractmethod
    def webhook_identity(cls, authorization: str, payload: Fields) -> str: ...

    @abstractmethod
    def maintain_watch(self, observed: bool) -> None: ...
