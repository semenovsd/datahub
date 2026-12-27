"""Bind OAuth consent to an active consumer and its registered callback."""

import re
from collections.abc import Mapping
from datetime import timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.app.models.db.generated import Consumer
from api.app.models.db.owners import owned_consumer
from api.app.models.errors import Unavailable
from api.app.services.consumers.credentials import RESOURCE, issue


async def consent_consumer(
    db: AsyncSession, owner_id: int, params: Mapping[str, str]
) -> Consumer | None:
    try:
        consumer = await owned_consumer(db, owner_id, UUID(params.get("client_id", "")))
    except (ValueError, Unavailable):
        return None
    if (
        not consumer.redirect_uri
        or params.get("redirect_uri") != consumer.redirect_uri
        or params.get("response_type") != "code"
        or params.get("code_challenge_method") != "S256"
        or params.get("resource") != RESOURCE
        or params.get("scope", "hub") != "hub"
        or not re.fullmatch(r"[A-Za-z0-9_-]{43}", params.get("code_challenge", ""))
    ):
        return None
    return consumer


async def finish_consent(
    db: AsyncSession, consumer: Consumer, params: Mapping[str, str], approved: bool
) -> str:
    query = {"state": params.get("state", "")}
    if approved:
        query["code"] = issue(
            db,
            consumer.id,
            "code",
            timedelta(minutes=3),
            challenge=params["code_challenge"],
            redirect_uri=consumer.redirect_uri,
        )
        await db.commit()
    else:
        query["error"] = "access_denied"
    callback = urlsplit(consumer.redirect_uri)
    return urlunsplit(
        callback._replace(
            query=urlencode(parse_qsl(callback.query) + list(query.items()))
        )
    )
