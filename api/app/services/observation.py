"""Collection demand and checkpoints shared by owner observation and subscriptions."""

from uuid import UUID, uuid4

from sqlalchemy import Select, exists, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from api.app.config import now
from api.app.interfaces.sources.connector import ChannelUpdate, UpdateGap
from api.app.interfaces.sources.registry import observation_source, observer_for
from api.app.models.contracts import EVENT
from api.app.models.db.generated import (
    Consumer,
    Delivery,
    Event,
    Position,
    Source,
    Subscription,
)
from api.app.models.db.session import provider_sessions
from api.app.models.errors import Unavailable


def observed_positions() -> Select[tuple[Position]]:
    subscriptions = (
        select(Subscription.id)
        .join(Consumer)
        .where(
            Subscription.channel_id == Position.channel_id,
            Subscription.location == Position.location,
            Subscription.active,
            Consumer.active,
            Subscription.expires > now(),
        )
        .correlate(Position)
    )
    return (
        select(Position)
        .join(Source)
        .where(
            Source.active,
            or_(Position.owner_after.is_not(None), subscriptions.exists()),
        )
    )


def lock_position(db: Session, source_id: UUID, location: str) -> Position:
    db.execute(
        insert(Position)
        .values(channel_id=source_id, location=location, cursor="")
        .on_conflict_do_nothing(constraint="hub_observer_position")
    )
    return db.scalars(
        select(Position)
        .where(Position.channel_id == source_id, Position.location == location)
        .with_for_update()
    ).one()


async def configure_observation(
    db: AsyncSession, channel: Source, location: str, enabled: bool
) -> None:
    if not enabled:
        await db.execute(
            update(Position)
            .where(Position.channel_id == channel.id, Position.location == location)
            .values(owner_after=None)
        )
        return
    connector = observation_source(channel)
    if (
        not channel.active
        or not connector.events
        or not connector.allows_location(location)
        or location not in await run_in_threadpool(connector.locations)
    ):
        raise Unavailable()
    position = await db.run_sync(lock_position, channel.id, location)
    if position.owner_after is not None:
        return
    cursor, after = await run_in_threadpool(observer_for(channel).baseline, location)
    if await db.scalar(observed_positions().where(Position.id == position.id)) is None:
        position.cursor = cursor
    position.owner_after = after


def record_update(db: Session, change: ChannelUpdate) -> None:
    channel = db.scalar(
        select(Source).where(Source.id == change.channel_id, Source.active)
    )
    if channel is None:
        return
    connector = observation_source(channel)
    if change.event not in connector.events or not connector.allows_location(
        change.location
    ):
        return
    owned = db.scalar(
        select(
            exists().where(
                Position.channel_id == channel.id,
                Position.location == change.location,
                Position.owner_after < change.position,
            )
        )
    )
    subscribers = (
        list(
            db.scalars(
                select(Subscription.id)
                .join(Consumer)
                .where(
                    Subscription.channel_id == channel.id,
                    Subscription.location == change.location,
                    Subscription.active,
                    Consumer.active,
                    Subscription.expires > now(),
                    Subscription.start_after < change.position,
                )
            )
        )
        if change.event == EVENT
        else []
    )
    if not owned and not subscribers:
        return
    identity = {
        "channel_id": channel.id,
        "kind": change.event,
        "location": change.location,
        "native": change.native,
    }
    event_id = db.scalar(
        insert(Event)
        .values(
            **identity,
            id=uuid4(),
            position=change.position,
            payload=change.payload,
            observed=now(),
        )
        .on_conflict_do_nothing(constraint="hub_event_identity")
        .returning(Event.id)
    )
    if event_id is None:
        event_id = db.scalars(select(Event.id).filter_by(**identity)).one()
    if subscribers:
        db.execute(
            insert(Delivery)
            .values(
                [
                    {
                        "id": uuid4(),
                        "subscription_id": s,
                        "event_id": event_id,
                        "attempts": 0,
                        "state": "pending",
                        "due": now(),
                    }
                    for s in subscribers
                ]
            )
            .on_conflict_do_nothing(constraint="hub_event_delivery")
        )


def collect(channel_id: str, location: str) -> None:
    with provider_sessions.begin() as db:
        position = db.scalar(
            observed_positions()
            .where(Position.channel_id == channel_id, Position.location == location)
            .with_for_update(of=Position, skip_locked=True)
        )
        if position is None:
            return
        try:
            with db.begin_nested():
                cursor = observer_for(position.channel).collect_updates(
                    location, position.cursor, lambda change: record_update(db, change)
                )
        except UpdateGap as gap:
            position.channel.status = "sync_gap"
            cursor = gap.cursor
        except Unavailable:
            return
        position.cursor = cursor
