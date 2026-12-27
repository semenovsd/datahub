import base64
import json
import logging
from collections.abc import Awaitable, Callable
from uuid import UUID, uuid4

from sqlalchemy import Text, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload
from starlette.concurrency import run_in_threadpool

from api.app.config import now
from api.app.interfaces.sources.base import ATTACHMENT_CHUNK
from api.app.interfaces.sources.connector import Action
from api.app.interfaces.sources.families import (
    SEARCH,
    SEND_CHAT,
    MessengerConnector,
    SearchSummary,
)
from api.app.interfaces.sources.registry import CONNECTORS, TOOLS
from api.app.models.contracts import (
    ATTACHMENT_ROUTE,
    EVENT,
    BatchTargets,
    Discover,
    Fields,
    GetMessage,
    Search,
    SendChat,
)
from api.app.models.db.catalog import (
    consumer_sources,
    current_source,
    location_native,
    message_ref,
    reference,
)
from api.app.models.db.generated import (
    Audit,
    Command,
    Consumer,
    LocationRef,
    MessageRef,
    Source,
)
from api.app.models.db.session import sessions
from api.app.models.errors import HubError, ProviderRejected, Unavailable
from api.app.models.messages import Message
from api.app.services.consumers.directory import directory_entries
from api.app.services.consumers.pages import (
    MCP_READS,
    ChatRecent,
    Directory,
    MailText,
    ReadAction,
    ReadContent,
    ResolvedChat,
    content_page,
    cursor_key,
    list_page,
    page,
    resume,
    size,
)
from api.app.services.consumers.search import search
from api.app.services.policies.access import ConsumerSource
from api.app.services.security import digest, seal, unseal

MCP_TOOLS = {**TOOLS, **MCP_READS}
MESSENGERS = tuple(
    provider
    for provider, cls in CONNECTORS.items()
    if issubclass(cls, MessengerConnector)
)


async def visible_tools(db: AsyncSession, integration: Consumer) -> list[str]:
    names = {"hub_discover", "commands_get"}
    for channel in await db.scalars(consumer_sources(integration)):
        access = await ConsumerSource.load(db, integration, channel)
        actions = access.granted_actions()
        names.update(action.tool for action in actions)
        if channel.provider in MESSENGERS and SEARCH in actions:
            names.add("chat_recent")
    return sorted(names)


async def resolve_private_chat(
    db: AsyncSession, consumer: Consumer, request: ChatRecent
) -> ResolvedChat:
    """Resolve across every authorized account before reading any history."""
    lookup = Directory(query=request.query, view="locations", action_id=SEARCH.id)
    sources = consumer_sources(consumer).where(Source.provider.in_(MESSENGERS))
    if request.provider:
        sources = sources.where(Source.provider == request.provider)
    if request.connection_id:
        sources = sources.where(Source.id == request.connection_id)
    match: ResolvedChat | None = None
    for channel in await db.scalars(sources):
        entries = await directory_entries(db, consumer, channel, lookup, None, None)
        for entry in entries:
            if entry.get("kind") != "private" or not lookup.terms.matches(
                str(entry["label"])
            ):
                continue
            if match is not None:
                raise HubError(
                    "Multiple private chats matched. Specify provider or connection_id. "
                    "Use hub_discover and messages_search to select by ref.",
                    409,
                )
            match = ResolvedChat(
                connection_id=channel.id,
                location=UUID(str(entry["ref"])),
                chat=str(entry["label"]),
                latest=request.latest,
                cursor=request.cursor,
                max_bytes=request.max_bytes,
            )
    if match is None:
        raise HubError(
            "No private chat matched all whole words. Use hub_discover to check available names.",
            404,
        )
    return match


async def resolve_directory(
    db: AsyncSession, integration: Consumer, target: UUID | None
) -> tuple[list[Source], LocationRef | None, Message | None]:
    channels = consumer_sources(integration)

    message = None
    place = None
    if target and await db.scalar(channels.where(Source.id == target)) is None:
        place = await db.scalar(
            select(LocationRef).where(
                LocationRef.id == target,
                LocationRef.channel_id.in_(channels.with_only_columns(Source.id)),
            )
        )
        if place:
            channels = channels.where(Source.id == place.channel_id)
        else:
            ref = await message_ref(db, integration, target)
            connector = await ConsumerSource.bind(
                db, integration, ref.channel, message=ref.native
            )
            message = await run_in_threadpool(connector.catalog_message, ref.native)
            channels = channels.where(Source.id == ref.channel_id)
    elif target:
        channels = channels.where(Source.id == target)

    return list(await db.scalars(channels)), place, message


async def discovery(
    db: AsyncSession, integration: Consumer, request: Discover
) -> Fields:
    target = request.target_ref
    sources, place, message = await resolve_directory(db, integration, target)
    if isinstance(request, Directory):
        results: list[Fields] = []
        for channel in sources:
            if request.provider and channel.provider != request.provider:
                continue
            results.extend(
                await directory_entries(
                    db, integration, channel, request, place, message
                )
            )
        return list_page(integration, request, "targets", results)
    fields = request.model_dump(mode="json")
    needle = str(fields.get("query", "")).casefold()
    results = []
    for channel in sources:
        connector = await ConsumerSource.load(db, integration, channel)
        await connector.resolve_locations(None, require_labels=True)
        actions = connector.actions()
        event_rules = connector.rules_for(EVENT)
        await connector.index_locations()
        catalog = {
            p.native: p
            for p in await db.scalars(
                select(LocationRef).where(LocationRef.channel_id == channel.id)
            )
        }
        cards = []
        for definition in actions:
            action = definition.id
            if fields.get("action_id") and fields["action_id"] != action:
                continue
            rules = connector.rules_for(action)
            if message:
                try:
                    rules = connector.catalog_rules(definition, message)
                except Unavailable:
                    continue
            if place:
                rules = tuple(
                    rule
                    for rule in rules
                    if rule.location == place.native
                    or place.native in connector.destinations(definition, (rule,))
                )
            if not rules:
                continue
            origins = sorted({rule.location for rule in rules})
            destinations = sorted(connector.destinations(definition, rules))
            unknown = set(destinations) - catalog.keys()
            if unknown:
                catalog.update(
                    {
                        p.native: p
                        for p in await db.scalars(
                            select(LocationRef).where(
                                LocationRef.channel_id == channel.id,
                                LocationRef.native.in_(unknown),
                            )
                        )
                    }
                )
            searchable = [
                channel.name,
                action,
                definition.label,
                *(catalog[p].label for p in origins + destinations if p in catalog),
            ]
            if needle and not any(needle in label.casefold() for label in searchable):
                continue
            if isinstance(definition, SearchSummary):
                cards.append(definition.description)
                continue
            cards.append(
                {
                    **definition.description,
                    "locations": [
                        {"ref": str(catalog[p].id), "label": catalog[p].label}
                        for p in origins
                        if p in catalog
                    ],
                    "destinations": [
                        {"ref": str(catalog[p].id), "label": catalog[p].label}
                        for p in destinations
                        if p in catalog
                    ],
                }
            )
        event_scopes = [
            {
                "location": str(catalog[r.location].id),
                "label": catalog[r.location].label,
            }
            for r in event_rules
            if r.location in catalog
            and not message
            and (not place or place.native == r.location)
            and (
                not needle
                or needle in (channel.name + " " + catalog[r.location].label).casefold()
            )
        ]
        await connector.check_current()
        if cards or event_scopes:
            results.append(
                {
                    "target_ref": str(target or channel.id),
                    "connection_id": str(channel.id),
                    "name": channel.name,
                    "actions": cards,
                    "events": {EVENT: event_scopes} if event_scopes else {},
                }
            )
    return {"targets": results}


async def command_native(
    db: AsyncSession, consumer: Consumer, channel: Source, payload: Fields
) -> str | None:
    if not payload.get("message_ref"):
        return None
    entry = await message_ref(db, consumer, str(payload["message_ref"]))
    if entry.channel_id != channel.id:
        raise Unavailable()
    return entry.native


async def prepare_dispatch(
    db: AsyncSession,
    access: ConsumerSource,
    action: str,
    payload: Fields,
    native: str | None,
) -> Callable[[UUID], Awaitable[Fields | None]]:
    if "message_refs" not in payload:
        execute = await run_in_threadpool(
            access.prepare_command, action, payload, native
        )

        async def dispatch(command_id: UUID) -> Fields | None:
            if location := payload.get("location_native"):
                # Serialize provider writes across consumers without blocking
                # directory updates or token refresh in other transactions.
                lock_key = func.hashtextextended(LocationRef.id.cast(Text), 0)
                locked = await db.scalar(
                    select(LocationRef.id, func.pg_advisory_xact_lock(lock_key)).where(
                        LocationRef.channel_id == access.channel.id,
                        LocationRef.native == location,
                    )
                )
                if locked is None:
                    raise Unavailable()
            await access.check_current(command_id)
            return await run_in_threadpool(execute)

        return dispatch

    # The connection is already bound to this consumer. Do not resolve foreign IDs.
    refs = BatchTargets(message_refs=payload["message_refs"]).message_refs
    rows = await db.execute(
        select(MessageRef.id, MessageRef.native).where(
            MessageRef.channel_id == access.channel.id, MessageRef.id.in_(refs)
        )
    )
    entries = {str(ref): native for ref, native in rows}
    if len(entries) != len(refs):
        raise Unavailable()
    return await run_in_threadpool(access.prepare_batch, action, payload, entries)


async def submit(
    db: AsyncSession, integration: Consumer, action: str, payload: Fields
) -> Fields:
    key = str(payload.pop("request_key"))
    if payload.get("message_ref"):
        channel = (
            await message_ref(db, integration, str(payload["message_ref"]))
        ).channel
    else:
        channel = await current_source(db, integration, str(payload["connection_id"]))
    if action == SEND_CHAT.id and "chat_ref" not in payload:
        access = await ConsumerSource.load(db, integration, channel)
        # Pin the native recipient once. The worker must never resolve a mutable alias.
        payload["chat_ref"] = await run_in_threadpool(
            access.resolve_chat, payload.get("username"), payload.get("chat_id")
        )
    else:
        access = await ConsumerSource.load(db, integration, channel)
        definition = access.granted_action(action)
        for field in definition.location_arguments:
            payload[field] = await location_native(db, channel, str(payload[field]))
    checksum = digest(json.dumps([action, payload], sort_keys=True))
    locked = await db.scalar(
        select(Consumer)
        .where(Consumer.id == integration.id, Consumer.active)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked is None:
        raise Unavailable()
    native = await command_native(db, locked, channel, payload)
    connector = await ConsumerSource.bind(
        db,
        locked,
        channel,
        location=payload.get("chat_ref") or payload.get("location_native"),
        message=native,
    )
    connector.action(action)
    existing = await db.scalar(
        select(Command).where(
            Command.integration_id == locked.id,
            Command.channel_id == channel.id,
            Command.key == key,
        )
    )
    if existing:
        if checksum != existing.fingerprint:
            raise HubError("This key was already used with different arguments.", 409)
        # A completed draft or moved message may no longer exist at its old ID.
        return receipt(existing, locked)
    await prepare_dispatch(db, connector, action, payload, native)
    command = Command(
        id=uuid4(),
        integration_id=locked.id,
        channel_id=channel.id,
        key=key,
        action=action,
        fingerprint=checksum,
        payload=seal(payload),
        created=now(),
        updated=now(),
        state="pending",
    )
    db.add(command)
    return receipt(command, locked)


def receipt(command: Command, consumer: Consumer) -> Fields:
    response: Fields = {"command_id": str(command.id), "state": command.state}
    if command.result:
        saved = unseal(command.result)
        if saved["revision"] == consumer.revision:
            response["result"] = saved["data"]
    return response


async def execute_command(command_id: str) -> None:
    async with sessions() as db:
        command = await db.scalar(
            select(Command)
            .options(joinedload(Command.channel))
            .where(Command.id == command_id)
            .with_for_update(of=Command)
        )
        if command is None or command.state != "queued":
            return
        integration = await db.scalar(
            select(Consumer)
            .where(Consumer.id == command.integration_id)
            .with_for_update()
        )
        channel = command.channel
        payload = unseal(command.payload)
        try:
            native = await command_native(db, integration, channel, payload)
            connector = await ConsumerSource.bind(
                db,
                integration,
                channel,
                location=payload.get("chat_ref") or payload.get("location_native"),
                message=native,
            )
            dispatch = await prepare_dispatch(
                db, connector, command.action, payload, native
            )
        except HubError as exc:
            state = "denied" if isinstance(exc, Unavailable) else "rejected"
            command.state, command.payload, command.updated = state, "", now()
            db.add(
                Audit(
                    integration_id=integration.id,
                    channel_id=channel.id,
                    operation=command.action,
                    outcome=state,
                    revision=integration.revision,
                    created=now(),
                )
            )
            await db.commit()
            return
        command.state, command.updated = "executing", now()
        await db.commit()
        await dispatch_command(db, command, integration, dispatch)


def command_outcome(data: Fields | None) -> str:
    if not data:
        return "accepted"
    if data.get("partial"):
        return "partial"
    if "outcomes" in data:
        states = set(data["outcomes"].values())
        return states.pop() if len(states) == 1 else "partial"
    return "accepted"


async def dispatch_command(
    db: AsyncSession,
    command: Command,
    integration: Consumer,
    dispatch: Callable[[UUID], Awaitable[Fields | None]],
) -> None:
    command_id, consumer_id, source_id, action, revision = (
        command.id,
        integration.id,
        command.channel_id,
        command.action,
        integration.revision,
    )
    state = "outcome_unknown"
    result = None
    try:
        data = await dispatch(command_id)
        if data:
            native = data.pop("message_native", None)
            if isinstance(native, str):
                data["message_ref"] = await reference(db, command.channel, native)
            result = seal({"revision": revision, "data": data})
        state = command_outcome(data)
    except Unavailable:
        state = "denied"
    except ProviderRejected:
        state = "rejected"
    except (OSError, HubError) as exc:
        logging.getLogger(__name__).warning(
            "Provider did not confirm command %s (%s)", command.id, type(exc).__name__
        )
    finally:
        if state == "outcome_unknown":
            await db.rollback()
        saved = await db.scalar(
            update(Command)
            .where(Command.id == command_id, Command.state == "executing")
            .values(state=state, payload="", result=result, updated=now())
            .returning(Command.id)
        )
        # Recovery may have recorded an unknown outcome already.
        if saved is not None:
            db.add(
                Audit(
                    integration_id=consumer_id,
                    channel_id=source_id,
                    operation=action,
                    outcome=state,
                    revision=revision,
                    created=now(),
                )
            )
        await db.commit()


async def catalog_target(
    db: AsyncSession, integration: Consumer, name: str, fields: Fields
) -> tuple[ConsumerSource, Action, Fields]:
    target = fields["target_ref"]
    place = await db.scalar(
        select(LocationRef)
        .join(Source)
        .where(
            LocationRef.id == target,
            Source.owner_id == integration.owner_id,
            Source.active,
        )
    )
    if place:
        channel = await current_source(db, integration, place.channel_id)
        target_type, binding = (
            "location",
            {"connection_id": str(channel.id), "location_native": place.native},
        )
    elif (
        await db.scalar(
            select(Source.id).where(
                Source.id == target,
                Source.owner_id == integration.owner_id,
                Source.active,
            )
        )
        is not None
    ):
        channel = await current_source(db, integration, target)
        target_type, binding = "channel", {"connection_id": str(channel.id)}
    else:
        entry = await message_ref(db, integration, target)
        channel = entry.channel

        target_type, binding = "message", {"message_ref": target}
    connector = await ConsumerSource.load(db, integration, channel)
    action = connector.granted_action(str(fields["action_id"]))
    # Submission resolves and verifies the exact message in prepare_dispatch.
    if name == "actions_read":
        await connector.resolve_locations(place.native if place else None)
        if target_type == "message":
            await run_in_threadpool(
                connector.message_rules, "messages_get", entry.native
            )
    batch = action.batch and "message_refs" in fields["arguments"]
    expected = "channel" if batch else action.target
    if action.tool != name or expected != target_type:
        raise Unavailable()
    return connector, action, binding


async def message_source(
    db: AsyncSession, consumer: Consumer, identifier: UUID
) -> tuple[ConsumerSource, str]:
    """Resolve a consumer's message reference and bind its current source policy."""
    ref = await message_ref(db, consumer, identifier)
    connector = await ConsumerSource.bind(db, consumer, ref.channel, message=ref.native)
    return connector, ref.native


def attachment_page(
    connector: ConsumerSource, native: str, part: str, offset: int
) -> Fields:
    # One extra byte distinguishes EOF from a full page without relying on a size estimate.
    content = b"".join(
        connector.attachment_chunks(native, part, offset, ATTACHMENT_CHUNK + 1)
    )
    return {
        "base64": base64.b64encode(content[:ATTACHMENT_CHUNK]).decode("ascii"),
        "next_offset": offset + ATTACHMENT_CHUNK
        if len(content) > ATTACHMENT_CHUNK
        else None,
    }


async def invoke(
    db: AsyncSession,
    integration: Consumer,
    name: str,
    raw: Fields,
    *,
    mcp: bool = False,
) -> Fields:
    model = (MCP_TOOLS if mcp else TOOLS).get(name)
    if model is None:
        raise Unavailable()
    request = model.model_validate(raw)
    if isinstance(request, ChatRecent):
        request = await resolve_private_chat(db, integration, request)
    if isinstance(request, Search):
        return await search(db, integration, request)
    # Keep the original chat_ref + text fingerprint for retries from older clients.
    fields = request.model_dump(mode="json", exclude_none=isinstance(request, SendChat))
    if isinstance(request, Discover):
        return await discovery(db, integration, request)
    if isinstance(request, GetMessage):
        wanted = request.fields
        connector, native = await message_source(db, integration, request.message_ref)
        response: Fields = {
            "message_ref": fields["message_ref"],
            "connection_id": str(connector.channel.id),
        }
        if request.attachment_part:
            response.update(
                await run_in_threadpool(
                    attachment_page,
                    connector,
                    native,
                    request.attachment_part,
                    request.offset,
                )
            )
        else:
            msg = await run_in_threadpool(
                connector.read,
                native,
                body="body" in wanted or "attachments" in wanted,
            )
            if "status" in wanted:
                response["status"] = msg.status()
            if "sender" in wanted:
                response["sender"] = msg.sender
            if "subject" in wanted:
                response["subject"] = msg.subject
            if "body" in wanted:
                offset = request.offset
                text = msg.body
                if (
                    isinstance(request, ReadContent)
                    and msg.body_is_html
                    and not request.raw_html
                ):
                    text = await run_in_threadpool(MailText.extract, text)
                    response["format"] = "html_text"
                response["body"] = text[offset : offset + 100000]
                response["next_offset"] = (
                    offset + 100000 if offset + 100000 < len(text) else None
                )
            if "attachments" in wanted:
                response["attachments"] = [
                    {
                        "part": a.part,
                        "filename": a.filename,
                        "size": a.size,
                        "content_type": a.content_type,
                        "download_path": ATTACHMENT_ROUTE.format(
                            identifier=request.message_ref, part=a.part
                        ),
                    }
                    for a in msg.attachments
                ]
        await connector.check_current()
        return (
            content_page(request, response)
            if isinstance(request, ReadContent)
            else response
        )
    if name == "commands_get":
        command = await db.scalar(
            select(Command).where(
                Command.id == fields["command_id"],
                Command.integration_id == integration.id,
            )
        )
        if not command:
            raise Unavailable()
        if command.result:
            await current_source(db, integration, command.channel_id)
        return receipt(command, integration)
    if name in ("actions_read", "actions_submit"):
        connector, action, binding = await catalog_target(db, integration, name, fields)
        if not action.is_command:
            arguments = dict(fields["arguments"])
            if isinstance(request, ReadAction) and action.continuation:
                start, following = action.continuation
                key = cursor_key(integration, request, [action.id])
                if request.cursor:
                    arguments[start] = resume(request.cursor, key)["position"]
                if action.collection:
                    values = action.arguments.model_validate(arguments)
                    arguments["limit"] = min(request.limit, values.limit)
            response = await run_in_threadpool(
                connector.read_action,
                action.id,
                arguments,
                native=await command_native(
                    db, integration, connector.channel, binding
                ),
                location=binding.get("location_native"),
            )
            await connector.check_current()
            if isinstance(request, ReadAction):
                if isinstance(action, SearchSummary):
                    return list_page(
                        integration, request, "senders", response["senders"]
                    )
                cursor = None
                if action.continuation and response[following] is not None:
                    cursor = seal({"key": key, "position": response[following]})
                count = len(response[action.collection]) if action.collection else 1
                summary = page(count, cursor, response)
                if size(summary) > request.max_bytes:
                    raise HubError(
                        "The action exceeds max_bytes. Narrow your request.", 413
                    )
                return summary
            return response
        arguments = dict(fields["arguments"])
        if action.batch and "message_refs" in arguments:
            batch = BatchTargets(message_refs=arguments.pop("message_refs"))
            binding.update(batch.model_dump(mode="json"))
        args = action.arguments.model_validate(arguments).model_dump(mode="json")
        return await submit(
            db,
            integration,
            action.id,
            {**args, **binding, "request_key": fields["request_key"]},
        )
    return await submit(db, integration, name, fields)
