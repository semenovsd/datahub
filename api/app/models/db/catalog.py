"""Opaque references and sources visible to one consumer."""

from uuid import UUID, uuid4

from sqlalchemy import Select, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from api.app.models.db.generated import (
    Consumer,
    LocationRef,
    MessageRef,
    Source,
    SourcePolicy,
)
from api.app.models.errors import Unavailable


def consumer_sources(consumer: Consumer) -> Select[tuple[Source]]:
    return (
        select(Source)
        .join(SourcePolicy, SourcePolicy.source_id == Source.id)
        .join(Consumer, SourcePolicy.consumer_id == Consumer.id)
        .where(
            Consumer.id == consumer.id,
            Consumer.active,
            Source.owner_id == Consumer.owner_id,
            Source.active,
        )
        .order_by(Source.id)
    )


async def current_source(
    db: AsyncSession, integration: Consumer, identifier: str | UUID
) -> Source:
    channel = await db.scalar(
        consumer_sources(integration).where(Source.id == identifier)
    )
    if channel is None:
        raise Unavailable()
    return channel


async def message_ref(
    db: AsyncSession, consumer: Consumer, ref: str | UUID
) -> MessageRef:
    query = (
        select(MessageRef)
        .options(joinedload(MessageRef.channel))
        .where(
            MessageRef.id == ref,
            MessageRef.channel_id.in_(
                consumer_sources(consumer).with_only_columns(Source.id)
            ),
        )
    )
    entry = await db.scalar(query)
    if entry is None:
        raise Unavailable()
    return entry


async def location_native(db: AsyncSession, channel: Source, ref: str) -> str:
    row = await db.scalar(
        select(LocationRef).where(
            LocationRef.channel_id == channel.id, LocationRef.id == ref
        )
    )
    if not row:
        raise Unavailable()
    return row.native


async def reference(db: AsyncSession, channel: Source, native: str) -> str:
    query = insert(MessageRef).values(id=uuid4(), channel_id=channel.id, native=native)
    identifier = await db.scalar(
        query.on_conflict_do_nothing(constraint="hub_message_identity").returning(
            MessageRef.id
        )
    )
    if identifier is None:
        identifier = await db.scalar(
            select(MessageRef.id).where(
                MessageRef.channel_id == channel.id, MessageRef.native == native
            )
        )
    return str(identifier)
