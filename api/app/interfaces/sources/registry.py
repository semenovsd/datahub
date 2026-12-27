"""The installation's connector classes, indexed by their persisted provider IDs."""

from inspect import isabstract

from api.app.interfaces.sources.connector import Connector, Observable
from api.app.interfaces.sources.families import READ, SEARCH
from api.app.interfaces.sources.gmail import GmailConnector
from api.app.interfaces.sources.mail import MailRuConnector, YandexConnector
from api.app.interfaces.sources.telegram import TelegramConnector
from api.app.interfaces.sources.whatsapp import WhatsAppConnector
from api.app.models.contracts import (
    CatalogCommand,
    CatalogRead,
    Discover,
    GetCommand,
    Input,
)
from api.app.models.db.generated import Source
from api.app.models.errors import HubError, Unavailable


def registry(*classes: type[Connector]) -> dict[str, type[Connector]]:
    providers: dict[str, type[Connector]] = {}
    for cls in classes:
        if cls.id in providers:
            raise ValueError(f"Duplicate connector identifier {cls.id}: {cls.__name__}")
        if not cls.id or len(cls.id) > Source.provider.type.length:
            raise ValueError(
                f"{cls.__name__}: provider ID does not fit Source.provider"
            )
        if isabstract(cls):
            raise TypeError(
                f"{cls.__name__}: missing methods {sorted(cls.__abstractmethods__)}"
            )
        if not cls.methods:
            raise ValueError(f"{cls.id}: at least one connection method is required")
        if len({method.id for method in cls.methods}) != len(cls.methods):
            raise ValueError(f"{cls.id}: duplicate connection method")
        if len({action.id for action in cls.actions}) != len(cls.actions):
            raise ValueError(f"{cls.id}: duplicate action")
        for action in cls.actions:
            if action.batch and (
                not action.is_command or action.target != "message" or action.needs_body
            ):
                raise ValueError(
                    f"{cls.id}: only metadata-only message commands support batching"
                )
            if action.tool in (
                "actions_submit",
                "actions_read",
            ) and action.arguments.model_fields.keys() & {
                "message_ref",
                "message_refs",
                "connection_id",
                "request_key",
                "location_native",
            }:
                raise ValueError(f"{cls.id}: {action.id} shadows a hub routing field")
            if not callable(getattr(cls, action.method, None)):
                raise TypeError(
                    f"{cls.id}: action {action.id} has no handler {action.method}"
                )
        if cls.events and not issubclass(cls, Observable):
            raise ValueError(f"{cls.id}: events require an observation implementation")
        providers[cls.id] = cls
    return providers


CONNECTORS = registry(
    MailRuConnector,
    YandexConnector,
    GmailConnector,
    TelegramConnector,
    WhatsAppConnector,
)


TOOLS: dict[str, type[Input]] = {
    "hub_discover": Discover,
    "commands_get": GetCommand,
    "actions_submit": CatalogCommand,
    "actions_read": CatalogRead,
}
COMMAND_TOOLS = {
    op.tool for cls in CONNECTORS.values() for op in cls.actions if op.is_command
}
for provider in CONNECTORS.values():
    for action in provider.actions:
        if action.tool in ("actions_submit", "actions_read"):
            if action.is_command != (action.tool == "actions_submit"):
                raise ValueError(f"{provider.id}: incompatible route for {action.id}")
            continue
        if not action.is_command and action not in (READ, SEARCH):
            raise ValueError(
                f"{provider.id}: expose custom read {action.id} through actions_read"
            )
        if (
            action.tool != action.id
            or TOOLS.setdefault(action.tool, action.arguments) is not action.arguments
        ):
            raise ValueError(f"{provider.id}: inconsistent public tool {action.tool}")


def connector_type(provider: str) -> type[Connector]:
    try:
        return CONNECTORS[provider]
    except KeyError:
        raise HubError(f"Неизвестный коннектор {provider}.", 404) from None


def owner_source(channel: Source, owner: int) -> Connector:
    if owner != channel.owner_id:
        raise Unavailable()
    return connector_type(channel.provider)(channel, policy=None)


def observation_source(channel: Source) -> Connector:
    """Internal collection uses the source session shared by its subscriptions."""
    return connector_type(channel.provider)(channel, policy=None)


def observer_for(channel: Source) -> Observable:
    connector = observation_source(channel)
    if not isinstance(connector, Observable) or not connector.events:
        raise Unavailable()
    return connector
