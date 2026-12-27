from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.app.config import PUBLIC_URL, now
from api.app.models.db.generated import Consumer, Credential
from api.app.models.errors import HubError
from api.app.services.security import digest, random_token

RESOURCE = PUBLIC_URL + "/mcp"


async def authenticate(header: str, *, mcp: bool, db: AsyncSession) -> Consumer:
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not 20 <= len(token) <= 512:
        raise HubError("A consumer token is required.", 401)
    hashed = digest(token)
    consumer = await db.scalar(
        select(Consumer).where(Consumer.active, Consumer.service_hash == hashed)
    )
    if consumer is None and mcp:
        consumer = await db.scalar(
            select(Consumer)
            .join(Credential)
            .where(
                Consumer.active,
                Credential.token_hash == hashed,
                Credential.kind == "access",
                Credential.resource == RESOURCE,
                Credential.expires > now(),
            )
        )
    if consumer is None:
        raise HubError("The token has expired or been revoked.", 401)
    return consumer


def issue(
    db: AsyncSession,
    consumer_id: UUID,
    kind: str,
    lifetime: timedelta,
    *,
    challenge: str = "",
    redirect_uri: str = "",
) -> str:
    token = random_token()
    db.add(
        Credential(
            id=uuid4(),
            integration_id=consumer_id,
            kind=kind,
            expires=now() + lifetime,
            resource=RESOURCE,
            token_hash=digest(token),
            challenge=challenge,
            redirect_uri=redirect_uri,
        )
    )
    return token
