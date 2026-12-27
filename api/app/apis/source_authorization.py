"""Start owner connections and bind provider redirects to the initiating browser session."""

from datetime import timedelta
from uuid import UUID

from fastapi import Request
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from api.app.apis.identity import SESSION_COOKIE
from api.app.config import now
from api.app.interfaces.sources.connector import AuthorizationRedirect, Connector
from api.app.models.contracts import Fields
from api.app.models.db.generated import OwnerSession, Source
from api.app.models.errors import HubError
from api.app.services.security import digest, seal, unseal


def handoff_key(request: Request, provider: str, state: str) -> str:
    browser = request.cookies.get(SESSION_COOKIE) or request.cookies.get(
        "sessionid", ""
    )
    return digest(f"oauth/{browser}/{provider}/{state}")[:40]


async def start_connection(
    request: Request,
    db: AsyncSession,
    connector: type[Connector],
    owner_id: int,
    method: str,
    fields: dict[str, str],
    *,
    json_callback: bool,
) -> Source | AuthorizationRedirect:
    popup = request.query_params.get("popup", "")
    if popup:
        try:
            popup = str(UUID(popup))
        except ValueError as exc:
            raise HubError("Некорректный идентификатор окна подключения.") from exc
    step = await run_in_threadpool(connector.connect, owner_id, method, fields)
    if isinstance(step, AuthorizationRedirect):
        db.add(
            OwnerSession(
                session_key=handoff_key(request, connector.id, step.state),
                session_data=seal(
                    {
                        "owner": owner_id,
                        "verifier": step.verifier,
                        "method": method,
                        "popup": popup,
                        "json": json_callback,
                    }
                ),
                expire_date=now() + timedelta(minutes=15),
            )
        )
    else:
        db.add(step)
    await db.commit()
    return step


def connection_status(source: Source) -> dict[str, str]:
    return {
        "status": source.status,
        "connection_id": str(source.id),
        "continue_url": f"/account/connections/{source.id}/",
    }


async def consume_handoff(
    request: Request, db: AsyncSession, owner_id: int, provider: str
) -> Fields:
    """Consume the expiring OAuth state once, in the browser session that initiated it."""
    key = handoff_key(request, provider, request.query_params.get("state", ""))
    encrypted = await db.scalar(
        delete(OwnerSession)
        .where(OwnerSession.session_key == key, OwnerSession.expire_date > now())
        .returning(OwnerSession.session_data)
    )
    await db.commit()
    if encrypted is None:
        raise HubError(
            "Не удалось подтвердить OAuth-сессию. Начните подключение заново."
        )
    binding = unseal(encrypted)
    if binding["owner"] != owner_id:
        raise HubError("Владелец подключения изменился.", 403)
    return binding
