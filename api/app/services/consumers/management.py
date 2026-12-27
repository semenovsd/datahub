from urllib.parse import urlsplit
from uuid import UUID, uuid4

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from api.app.interfaces.sources.registry import owner_source
from api.app.models.db.generated import (
    Consumer,
    Credential,
    Grant,
    Source,
    SourcePolicy,
    Subscription,
)
from api.app.models.errors import HubError, Unavailable
from api.app.services.security import digest, random_token


async def create_consumer(
    db: AsyncSession, owner_id: int, name: str, redirect_uri: str
) -> tuple[Consumer, str]:
    try:
        parsed = urlsplit(redirect_uri)
        _ = (
            parsed.port
        )  # Resolve the port during registration, before issuing credentials.
    except ValueError as exc:
        raise HubError("Некорректный адрес callback потребителя.") from exc
    if not (0 < len(name.strip()) <= 120):
        raise HubError("Укажите название потребителя длиной до 120 символов.")
    if redirect_uri and (
        len(redirect_uri) > 2048
        or parsed.fragment
        or parsed.username
        or parsed.password
        or not parsed.hostname
        or (
            parsed.scheme != "https"
            and not (
                parsed.scheme == "http"
                and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
            )
        )
    ):
        raise HubError(
            "Используйте HTTPS callback либо loopback-адрес локального клиента."
        )
    token = random_token()
    consumer = Consumer(
        id=uuid4(),
        owner_id=owner_id,
        name=name.strip(),
        redirect_uri=redirect_uri,
        service_hash=digest(token),
        active=True,
        revision=1,
    )
    db.add(consumer)
    await db.commit()
    return consumer, token


async def revoke(db: AsyncSession, owner_id: int, kind: str, identifier: UUID) -> str:
    disconnected = None
    if kind == "channel":
        affected = (
            select(SourcePolicy.consumer_id)
            .join(Source)
            .where(Source.id == identifier, Source.owner_id == owner_id)
        )
        await db.execute(
            update(Consumer)
            .where(Consumer.id.in_(affected))
            .values(revision=Consumer.revision + 1)
        )
        source = await db.scalar(
            select(Source)
            .where(Source.id == identifier, Source.owner_id == owner_id)
            .with_for_update()
        )
        if source is None:
            raise Unavailable()
        if source.active:
            # Provider revocation uses the original credentials after local denial commits.
            db.expunge(source)
            disconnected = owner_source(source, owner_id)
            cleanup = disconnected.cleanup_credentials()
            if cleanup:
                source.credentials = cleanup
                source.status = "disconnecting"
            await db.execute(
                update(Source)
                .where(Source.id == identifier)
                .values(active=False, credentials=cleanup, status=source.status)
            )
        await db.execute(
            update(Subscription)
            .where(Subscription.channel_id == identifier)
            .values(active=False, secret="")
        )
    elif kind == "integration":
        consumer = await db.scalar(
            select(Consumer)
            .where(Consumer.id == identifier, Consumer.owner_id == owner_id)
            .with_for_update()
        )
        if consumer is None:
            raise Unavailable()
        consumer.active, consumer.service_hash, consumer.revision = (
            False,
            None,
            consumer.revision + 1,
        )
        await db.execute(
            delete(Credential).where(Credential.integration_id == identifier)
        )
        await db.execute(
            update(Subscription)
            .where(Subscription.integration_id == identifier)
            .values(active=False, secret="")
        )
    elif kind in {"policy", "grant"}:
        query = select(SourcePolicy).join(Consumer).where(Consumer.owner_id == owner_id)
        query = (
            query.where(SourcePolicy.id == identifier)
            if kind == "policy"
            else query.join(Grant).where(Grant.id == identifier)
        )
        policy = await db.scalar(query.with_for_update(of=Consumer))
        if policy is None:
            raise Unavailable()
        await db.execute(
            update(Consumer)
            .where(Consumer.id == policy.consumer_id)
            .values(revision=Consumer.revision + 1)
        )
        if kind == "grant":
            await db.execute(delete(Grant).where(Grant.id == identifier))
        else:
            await db.execute(delete(Grant).where(Grant.policy_id == policy.id))
            await db.execute(
                update(Subscription)
                .where(
                    Subscription.integration_id == policy.consumer_id,
                    Subscription.channel_id == policy.source_id,
                )
                .values(active=False, secret="")
            )
            await db.delete(policy)
    elif kind == "subscription":
        sub = await db.scalar(
            select(Subscription)
            .join(Consumer)
            .where(Subscription.id == identifier, Consumer.owner_id == owner_id)
            .with_for_update()
        )
        if sub is None:
            raise Unavailable()
        sub.active, sub.secret = False, ""
    else:
        raise HubError("Неизвестный тип отзыва.", 404)
    await db.commit()
    return await run_in_threadpool(disconnected.disconnect) if disconnected else ""
