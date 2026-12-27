import hashlib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import BinaryIO, Concatenate
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from api.app.config import now
from api.app.models.contracts import Fields
from api.app.models.db.generated import Audit, Consumer
from api.app.models.db.session import sessions
from api.app.models.errors import HubError, Unavailable
from api.app.services.consumers.actions import invoke, message_source
from api.app.services.policies.access import ConsumerSource


async def provider_operation[T, **P](
    consumer_id: UUID,
    operation: Callable[Concatenate[AsyncSession, Consumer, P], Awaitable[T]],
    *arguments: P.args,
    **keywords: P.kwargs,
) -> T:
    """Execute one authenticated consumer operation and commit its results together."""
    async with sessions.begin() as db:
        consumer = await db.scalar(
            select(Consumer).where(Consumer.id == consumer_id, Consumer.active)
        )
        if consumer is None:
            raise Unavailable()
        return await operation(db, consumer, *arguments, **keywords)


@asynccontextmanager
async def audited(
    db: AsyncSession, consumer: Consumer, name: str
) -> AsyncIterator[None]:
    consumer_id, revision = consumer.id, consumer.revision
    try:
        yield
    except HubError:
        await db.rollback()
        async with sessions.begin() as audit:
            audit.add(
                Audit(
                    integration_id=consumer_id,
                    operation=name,
                    outcome="denied",
                    revision=revision,
                    created=now(),
                )
            )
        raise
    db.add(
        Audit(
            integration_id=consumer.id,
            operation=name,
            outcome="allowed",
            revision=consumer.revision,
            created=now(),
        )
    )


async def perform(
    db: AsyncSession,
    consumer: Consumer,
    name: str,
    fields: Fields,
    *,
    mcp: bool = False,
) -> Fields:
    async with audited(db, consumer, name):
        return await invoke(db, consumer, name, fields, mcp=mcp)


def copy_attachment(
    connector: ConsumerSource, native: str, part: str, destination: BinaryIO
) -> bytes:
    checksum = hashlib.sha256()
    for chunk in connector.attachment_chunks(native, part):
        destination.write(chunk)
        checksum.update(chunk)
    destination.flush()
    return checksum.digest()


async def prepare_attachment(
    db: AsyncSession,
    consumer: Consumer,
    identifier: UUID,
    part: str,
    destination: BinaryIO,
) -> bytes:
    """Finish the download and recheck the grant before releasing any bytes."""
    async with audited(db, consumer, "messages_get"):
        connector, native = await message_source(db, consumer, identifier)
        checksum = await run_in_threadpool(
            copy_attachment, connector, native, part, destination
        )
        await connector.check_current()
        return checksum
