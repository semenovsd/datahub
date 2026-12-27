import base64
import binascii
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import secrets
import socket
import ssl
import time
from datetime import timedelta
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload
from starlette.concurrency import run_in_threadpool

from api.app.config import now
from api.app.interfaces.sources.registry import observer_for
from api.app.models.contracts import EVENT, Fields, Input
from api.app.models.db.catalog import (
    consumer_sources,
    current_source,
    location_native,
    reference,
)
from api.app.models.db.generated import (
    Consumer,
    Delivery,
    Event,
    LocationRef,
    Position,
    Subscription,
)
from api.app.models.db.session import sessions
from api.app.models.errors import HubError, Unavailable
from api.app.services.observation import lock_position, observed_positions
from api.app.services.policies.access import ConsumerSource
from api.app.services.security import seal, unseal


class EventFilter(Input):
    connection_id: UUID
    location: UUID


class EventData(Input):
    connection_id: UUID
    message_ref: UUID


def signing_key(encoded: str) -> bytes:
    try:
        raw = base64.b64decode(encoded.removeprefix("whsec_"), validate=True)
    except (ValueError, binascii.Error) as exc:
        raise HubError("Invalid signing key.") from exc
    if not encoded.startswith("whsec_") or not 24 <= len(raw) <= 64:
        raise HubError("Provide a Standard Webhooks key of 24–64 bytes.")
    return raw


def post_event(
    url: str, secret: str, subscription: str, event_id: str, payload: Fields
) -> bytes:
    address = urlsplit(url)
    if (
        address.scheme != "https"
        or not address.hostname
        or address.username is not None
        or address.password is not None
        or address.fragment
        or address.port not in (None, 443)
    ):
        raise HubError("Subscriptions require a public HTTPS callback.")
    host = address.hostname.encode("idna").decode()
    pinned = json.loads(os.getenv("PRIVATE_WEBHOOK_ADDRESSES", "{}")).get(url)
    if pinned:
        # Only the administrator can pin an exact HTTPS URL to an explicit private address.
        ips = [str(ipaddress.ip_address(pinned))]
    else:
        ips = [
            info[4][0]
            for info in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        ]
        if not ips or any(
            not ipaddress.ip_address(ip).is_global
            or ipaddress.ip_address(ip).is_multicast
            for ip in ips
        ):
            raise HubError("The callback must resolve to a public HTTPS address.")
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    now = str(int(time.time()))
    signature = base64.b64encode(
        hmac.digest(
            signing_key(secret), f"{event_id}.{now}.".encode() + body, hashlib.sha256
        )
    ).decode()
    conn = http.client.HTTPSConnection(host, timeout=10)
    try:
        with socket.create_connection((ips[0], 443), timeout=10) as sock:
            conn.sock = ssl.create_default_context().wrap_socket(
                sock, server_hostname=host
            )
            path = address.path or "/"
            if address.query:
                path += "?" + address.query
            conn.request(
                "POST",
                path,
                body,
                {
                    "Content-Type": "application/json",
                    "webhook-id": event_id,
                    "webhook-timestamp": now,
                    "webhook-signature": "v1," + signature,
                    "X-MCP-Subscription-Id": subscription,
                },
            )
            response = conn.getresponse()
            if not 200 <= response.status < 300:
                raise HubError("The recipient did not acknowledge delivery.", 502)
            return response.read(8192)
    finally:
        conn.close()


async def subscription_locations(
    db: AsyncSession, consumer: Consumer, source_id: UUID
) -> dict[str, str]:
    source = await current_source(db, consumer, source_id)
    connector = await ConsumerSource.bind(db, consumer, source)
    locations = {rule.location for rule in connector.rules_for(EVENT)}
    await connector.index_locations()
    entries = await db.execute(
        select(LocationRef.id, LocationRef.label).where(
            LocationRef.channel_id == source_id, LocationRef.native.in_(locations)
        )
    )
    return {str(ref): label for ref, label in entries}


async def subscriptions(
    db: AsyncSession, integration: Consumer, method: str, params: Fields
) -> Fields:
    if method == "events/list":
        enabled = False
        for source in await db.scalars(consumer_sources(integration)):
            connector = await ConsumerSource.bind(db, integration, source)
            if connector.rules_for(EVENT):
                enabled = True
                break
        return {
            "events": [
                {
                    "name": EVENT,
                    "delivery": ["webhook"],
                    "description": "A new message in an allowed folder or chat.",
                    "inputSchema": EventFilter.model_json_schema(),
                    "payloadSchema": EventData.model_json_schema(),
                }
            ]
            if enabled
            else []
        }
    if method == "events/unsubscribe":
        await db.execute(
            update(Subscription)
            .where(
                Subscription.integration_id == integration.id,
                Subscription.id == UUID(str(params["id"])),
            )
            .values(active=False, secret="")
        )
        return {}
    if method != "events/subscribe" or params.get("name") != EVENT:
        raise Unavailable()
    filters = EventFilter.model_validate(params["arguments"])
    channel = await current_source(db, integration, filters.connection_id)
    location = await location_native(db, channel, str(filters.location))
    connector = await ConsumerSource.bind(db, integration, channel)
    if not any(rule.location == location for rule in connector.rules_for(EVENT)):
        raise Unavailable()
    dest = params["delivery"]
    if dest["mode"] != "webhook":
        raise HubError("A webhook is required.")
    url, secret = str(dest["url"]), str(dest["secret"])
    signing_key(secret)
    sid = uuid5(
        NAMESPACE_URL,
        json.dumps([str(integration.id), str(channel.id), EVENT, location, url]),
    )
    challenge = secrets.token_urlsafe()
    reply = await run_in_threadpool(
        post_event,
        url,
        secret,
        str(sid),
        secrets.token_hex(16),
        {"type": "verification", "challenge": challenge},
    )
    if not hmac.compare_digest(str(json.loads(reply).get("challenge", "")), challenge):
        raise HubError("The recipient did not confirm ownership of the callback URL.")
    expires = now() + timedelta(days=7)
    actor = (
        await db.scalars(
            select(Consumer)
            .where(Consumer.id == integration.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one()
    connector = await ConsumerSource.bind(db, actor, channel)
    if not any(rule.location == location for rule in connector.rules_for(EVENT)):
        raise Unavailable()
    position = await db.run_sync(lock_position, channel.id, location)
    existing = await db.scalar(
        select(Subscription).where(
            Subscription.id == sid, Subscription.active, Subscription.expires > now()
        )
    )
    if existing:
        start_after = existing.start_after
    else:
        cursor, start_after = await run_in_threadpool(
            observer_for(channel).baseline, location
        )
        if (
            not position.cursor
            or await db.scalar(observed_positions().where(Position.id == position.id))
            is None
        ):
            position.cursor = cursor
    values = {
        "secret": seal({"key": secret}),
        "url": url,
        "active": True,
        "expires": expires,
        "start_after": start_after,
    }
    await db.execute(
        insert(Subscription)
        .values(
            id=sid,
            integration_id=actor.id,
            channel_id=channel.id,
            location=location,
            created=now(),
            **values,
        )
        .on_conflict_do_update(index_elements=[Subscription.id], set_=values)
    )
    return {
        "id": str(sid),
        "refreshBefore": expires.isoformat(),
        "cursor": None,
        "truncated": params.get("cursor") is not None,
    }


async def deliver(identifier: str) -> None:
    async with sessions() as db:
        delivery = await db.scalar(
            select(Delivery)
            .options(
                joinedload(Delivery.event).joinedload(Event.channel),
                joinedload(Delivery.subscription),
            )
            .where(Delivery.id == identifier)
            .with_for_update(of=Delivery)
        )
        if delivery is None or delivery.state != "queued":
            return
        sub = delivery.subscription
        integration = (
            await db.scalars(
                select(Consumer)
                .where(Consumer.id == sub.integration_id)
                .with_for_update()
            )
        ).one()
        await db.refresh(sub, with_for_update=True)
        delivery.attempts += 1
        try:
            connector = await ConsumerSource.bind(
                db, integration, delivery.event.channel
            )
            if (
                delivery.event.kind != EVENT
                or sub.channel_id != delivery.event.channel_id
                or sub.location != delivery.event.location
                or not sub.active
                or sub.expires <= now()
                or delivery.event.position <= sub.start_after
            ):
                raise Unavailable()
            await run_in_threadpool(
                connector.message_rules,
                EVENT,
                delivery.event.native,
                location=sub.location,
            )
            message_id = await reference(
                db, delivery.event.channel, delivery.event.native
            )
            delivery.state = "sending"
        except Unavailable:
            delivery.state = "cancelled"
        delivery.due = now() + timedelta(minutes=2)
        await db.commit()
        if delivery.state != "sending":
            return
        try:
            await connector.check_current()
            if (
                await db.scalar(
                    select(Subscription.id).where(
                        Subscription.id == sub.id,
                        Subscription.active,
                        Subscription.secret == sub.secret,
                        Subscription.expires > now(),
                        Subscription.start_after < delivery.event.position,
                    )
                )
                is None
            ):
                raise Unavailable()
            event_id = str(delivery.event_id)
            await run_in_threadpool(
                post_event,
                sub.url,
                str(unseal(sub.secret)["key"]),
                str(sub.id),
                event_id,
                {
                    "eventId": event_id,
                    "name": EVENT,
                    "timestamp": delivery.event.observed.isoformat(),
                    "cursor": None,
                    "data": {
                        "connection_id": str(sub.channel_id),
                        "message_ref": message_id,
                    },
                },
            )
        except Unavailable:
            delivery.state = "cancelled"
        except (OSError, ValueError, HubError, http.client.HTTPException):
            delivery.state = "pending" if delivery.attempts < 10 else "failed"
            delivery.due = now() + timedelta(
                seconds=min(3600, 2**delivery.attempts * 5)
            )
        else:
            delivery.state = "delivered"
        await db.commit()
