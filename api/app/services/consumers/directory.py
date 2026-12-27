"""Small MCP catalog projections for sources, permission-scoped locations and actions."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from api.app.interfaces.sources.connector import Action
from api.app.interfaces.sources.families import SearchSummary
from api.app.models.contracts import EVENT, Fields
from api.app.models.db.generated import Consumer, LocationRef, Source
from api.app.models.errors import Unavailable
from api.app.models.messages import Message
from api.app.services.consumers.lexical import rank_labels
from api.app.services.consumers.pages import Directory
from api.app.services.policies.access import ConsumerSource


def action_card(action: Action, target: str) -> Fields:
    card: Fields = {
        "target_ref": target,
        "action_id": action.id,
        "call_tool": action.tool,
        "target_type": action.target,
        "description": action.label,
    }
    if action.tool != action.id:
        card.update(schema_version=1, input_schema=action.input_schema)
    return card


async def directory_entries(
    db: AsyncSession,
    consumer: Consumer,
    channel: Source,
    request: Directory,
    place: LocationRef | None,
    message: Message | None,
) -> list[Fields]:
    """Resolve a source summary without opening a mailbox or loading chat history."""
    needle = request.query.casefold()
    source_ref = str(channel.id)
    summary = (
        request.view == "auto"
        and not place
        and not message
        and (
            not needle
            or needle in channel.name.casefold()
            or needle == channel.provider
        )
    )
    access = await ConsumerSource.load(db, consumer, channel)
    if request.action_id and not any(
        action.id == request.action_id for action in access.granted_actions()
    ):
        return []
    if summary or (request.view == "actions" and not place and not message):
        actions = access.granted_actions()
    else:
        await access.resolve_locations(
            None,
            require_labels=message is None
            and (request.view != "actions" or place is not None),
        )
        actions = access.actions()
    if request.action_id:
        actions = tuple(action for action in actions if action.id == request.action_id)
    if summary:
        events = (
            [EVENT] if not request.action_id and access.policy.rules_for(EVENT) else []
        )
        if not actions and not events:
            return []
        return [
            {
                "connection_id": source_ref,
                "name": channel.name,
                "provider": channel.provider,
                "actions": [op.id for op in actions],
                "events": events,
            }
        ]
    if request.view == "actions" or message:
        cards = []
        for action in actions:
            if needle and needle not in (action.id + " " + action.label).casefold():
                continue
            if message:
                if action.target != "message":
                    continue
                try:
                    access.catalog_rules(action, message)
                except Unavailable:
                    continue
            if place and not any(
                rule.location == place.native for rule in access.rules_for(action.id)
            ):
                continue
            cards.append(action_card(action, str(request.target_ref or channel.id)))
        await access.check_current()
        return cards
    return await location_entries(db, access, request, actions, place)


async def location_entries(
    db: AsyncSession,
    access: ConsumerSource,
    request: Directory,
    actions: tuple[Action, ...],
    place: LocationRef | None,
) -> list[Fields]:
    """Emit one row per matching chat or folder, shared by all its actions."""
    allowed: dict[str, list[str]] = {}
    forwards: set[str] = set()
    for action in actions:
        if isinstance(action, SearchSummary):
            continue
        rules = access.rules_for(action.id)
        for native in {r.location for r in rules}:
            allowed.setdefault(native, []).append(action.id)
        forwards.update(access.destinations(action, rules))
    if not request.action_id:
        for native in {r.location for r in access.rules_for(EVENT)}:
            allowed.setdefault(native, []).append(EVENT)
    # A stored reference can outlive a rename or a chat leaving the directory.
    visible = allowed.keys() | forwards
    if place:
        visible.intersection_update({place.native})
    labels = {key: label for key in visible if (label := access.location_label(key))}
    if request.query:
        ranked = await run_in_threadpool(rank_labels, labels, request.terms)
        labels = {native: labels[native] for native in ranked}
    if not labels:
        return []
    await access.index_locations(labels.keys())
    query = select(LocationRef.native, LocationRef.id).where(
        LocationRef.channel_id == access.channel.id,
        LocationRef.native.in_(list(labels)),
    )
    refs = {key: ref for key, ref in await db.execute(query.order_by(LocationRef.id))}
    entries: list[Fields] = []
    order = labels.keys() if request.query else refs.keys()
    for native in order:
        row: Fields = {
            "connection_id": str(access.channel.id),
            "ref": str(refs[native]),
            "label": labels[native],
            "actions": allowed.get(native, []),
        }
        if kind := access.location_kind(native):
            row["kind"] = kind
            row["provider"] = access.channel.provider
        if native in forwards:
            row["forward_destination"] = True
        entries.append(row)
    await access.check_current()
    return entries
