from asyncio import Runner
from datetime import timedelta
from functools import cache

from sqlalchemy import delete, or_, select, update

from api.app.config import now
from api.app.interfaces.queue import app, queue_collection
from api.app.interfaces.sources.connector import WebhookSource
from api.app.interfaces.sources.registry import CONNECTORS, observation_source
from api.app.models.db.generated import (
    Audit,
    Command,
    Credential,
    Delivery,
    Event,
    Position,
    Source,
    Subscription,
)
from api.app.models.db.session import provider_sessions
from api.app.services.consumers.actions import execute_command
from api.app.services.events import deliver
from api.app.services.observation import collect, observed_positions


@cache
def worker_loop() -> Runner:
    """Keep async database connections on one loop in each Celery prefork child."""
    return Runner()


@app.task(name="hub.jobs.run_command")
def run_command(identifier: str) -> None:
    worker_loop().run(execute_command(identifier))


@app.task(name="hub.jobs.send_delivery")
def send_delivery(identifier: str) -> None:
    worker_loop().run(deliver(identifier))


app.task(name="hub.jobs.sync_folder")(collect)


@app.task(name="hub.jobs.dispatch")
def dispatch() -> None:
    timestamp = now()
    with provider_sessions.begin() as db:
        db.execute(
            update(Command)
            .where(
                Command.state == "executing",
                Command.updated < timestamp - timedelta(minutes=10),
            )
            .values(state="outcome_unknown", payload="")
        )
        db.execute(
            update(Command)
            .where(
                Command.state == "queued",
                Command.updated <= timestamp - timedelta(minutes=2),
            )
            .values(state="pending")
        )
        db.execute(delete(Credential).where(Credential.expires < timestamp))
        db.execute(
            update(Delivery)
            .where(Delivery.state.in_(("sending", "queued")), Delivery.due <= timestamp)
            .values(state="pending")
        )
        commands = list(
            db.scalars(
                select(Command.id)
                .where(Command.state == "pending")
                .order_by(Command.created)
                .limit(100)
                .with_for_update(skip_locked=True)
            )
        )
        deliveries = list(
            db.scalars(
                select(Delivery.id)
                .where(Delivery.state == "pending", Delivery.due <= timestamp)
                .order_by(Delivery.due)
                .limit(100)
                .with_for_update(skip_locked=True)
            )
        )
        db.execute(
            update(Command)
            .where(Command.id.in_(commands))
            .values(state="queued", updated=timestamp)
        )
        db.execute(
            update(Delivery)
            .where(Delivery.id.in_(deliveries))
            .values(state="queued", due=timestamp + timedelta(minutes=2))
        )
    for identifier in commands:
        app.send_task("hub.jobs.run_command", args=[str(identifier)])
    for identifier in deliveries:
        app.send_task("hub.jobs.send_delivery", args=[str(identifier)])


@app.task(name="hub.jobs.schedule_sync")
def schedule_sync() -> None:
    with provider_sessions() as db:
        for source_id, location in db.execute(
            observed_positions().with_only_columns(
                Position.channel_id, Position.location
            )
        ):
            queue_collection(str(source_id), location)

    # Revoked devices keep a deletion-only credential while their service is offline.
    with provider_sessions() as db:
        pending = db.scalars(
            select(Source)
            .where(~Source.active, Source.status == "disconnecting")
            .order_by(Source.id)
            .limit(10)
        ).all()
    for source in pending:
        observation_source(source).disconnect()


@app.task(name="hub.jobs.renew_watches")
def renew_watches() -> None:
    providers = [
        cls.id for cls in CONNECTORS.values() if issubclass(cls, WebhookSource)
    ]
    demand = select(observed_positions().subquery().c.channel_id).subquery()
    observed = Source.id.in_(select(demand.c.channel_id))
    with provider_sessions() as db:
        for source, watching in db.execute(
            select(Source, observed).where(
                Source.active,
                Source.provider.in_(providers),
                or_(observed, Source.watch_until.is_not(None)),
            )
        ):
            connector = observation_source(source)
            if isinstance(connector, WebhookSource):
                connector.maintain_watch(watching)


@app.task(name="hub.jobs.retention")
def retention() -> None:
    timestamp = now()
    with provider_sessions.begin() as db:
        db.execute(
            update(Command)
            .where(
                Command.state.in_(("queued", "pending")),
                Command.created < timestamp - timedelta(days=1),
            )
            .values(state="expired", payload="")
        )
        db.execute(
            update(Subscription)
            .where(Subscription.expires < timestamp)
            .values(active=False, secret="")
        )
        db.execute(delete(Audit).where(Audit.created < timestamp - timedelta(days=30)))
        expired = select(Event.id).where(
            Event.observed < timestamp - timedelta(days=30)
        )
        db.execute(delete(Delivery).where(Delivery.event_id.in_(expired)))
        db.execute(delete(Event).where(Event.id.in_(expired)))
