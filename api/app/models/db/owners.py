"""Account-scoped queries for the owner's connected sources, consumers and activity."""

from uuid import UUID

from sqlalchemy import Select, and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import contains_eager, defer, joinedload

from api.app.config import now
from api.app.models.db.generated import (
    Audit,
    Command,
    Consumer,
    Delivery,
    LocationRef,
    Source,
    SourcePolicy,
    Subscription,
)
from api.app.models.errors import Unavailable


def owner_sources(owner_id: int) -> Select[tuple[Source]]:
    return (
        select(Source)
        .options(defer(Source.credentials))
        .where(Source.owner_id == owner_id, Source.active)
        .order_by(Source.name, Source.id)
    )


def owner_consumers(owner_id: int) -> Select[tuple[Consumer]]:
    return (
        select(Consumer)
        .options(defer(Consumer.service_hash))
        .where(Consumer.owner_id == owner_id, Consumer.active)
        .order_by(Consumer.name, Consumer.id)
    )


async def owned_consumer(db: AsyncSession, owner_id: int, identifier: UUID) -> Consumer:
    consumer = await db.scalar(
        owner_consumers(owner_id).where(Consumer.id == identifier)
    )
    if consumer is None:
        raise Unavailable()
    return consumer


def owner_policies(owner_id: int, consumer_id: UUID) -> Select[tuple[SourcePolicy]]:
    return (
        select(SourcePolicy)
        .join(SourcePolicy.consumer)
        .join(SourcePolicy.source)
        .where(
            Consumer.id == consumer_id,
            Consumer.owner_id == owner_id,
            Consumer.active,
            Source.owner_id == owner_id,
            Source.active,
        )
        .options(contains_eager(SourcePolicy.source).defer(Source.credentials))
    )


def owner_subscriptions(
    owner_id: int, consumer_id: UUID
) -> Select[tuple[Subscription, str | None]]:
    return (
        select(Subscription, LocationRef.label)
        .join(Subscription.integration)
        .join(Subscription.channel)
        .outerjoin(
            LocationRef,
            and_(
                LocationRef.channel_id == Subscription.channel_id,
                LocationRef.native == Subscription.location,
            ),
        )
        .where(
            Consumer.id == consumer_id,
            Consumer.owner_id == owner_id,
            Consumer.active,
            Source.owner_id == owner_id,
            Source.active,
            Subscription.active,
            Subscription.expires > now(),
        )
        .options(
            defer(Subscription.secret),
            contains_eager(Subscription.channel).defer(Source.credentials),
        )
        .order_by(Subscription.created.desc())
    )


def owner_deliveries(owner_id: int) -> Select[tuple[Delivery]]:
    return (
        select(Delivery)
        .join(Delivery.subscription)
        .join(Subscription.integration)
        .where(Consumer.owner_id == owner_id)
        .options(
            contains_eager(Delivery.subscription).options(
                defer(Subscription.secret),
                contains_eager(Subscription.integration).defer(Consumer.service_hash),
                joinedload(Subscription.channel).defer(Source.credentials),
            )
        )
        .order_by(Delivery.due.desc())
        .limit(15)
    )


def owner_commands(owner_id: int) -> Select[tuple[Command]]:
    return (
        select(Command)
        .join(Command.integration)
        .where(Consumer.owner_id == owner_id)
        .options(
            defer(Command.payload),
            contains_eager(Command.integration).defer(Consumer.service_hash),
            joinedload(Command.channel).defer(Source.credentials),
        )
        .order_by(Command.updated.desc())
        .limit(15)
    )


def owner_audit(owner_id: int) -> Select[tuple[Audit]]:
    return (
        select(Audit)
        .join(Audit.integration)
        .where(Consumer.owner_id == owner_id)
        .options(
            contains_eager(Audit.integration).defer(Consumer.service_hash),
            joinedload(Audit.channel).defer(Source.credentials),
        )
        .order_by(Audit.created.desc())
        .limit(20)
    )
