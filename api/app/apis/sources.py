from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, Response

from api.app.apis.identity import DB, csrf, require_owner
from api.app.apis.source_authorization import connection_status, start_connection
from api.app.interfaces.sources.connector import (
    AuthorizationRedirect,
    InvalidConnectionFields,
)
from api.app.interfaces.sources.registry import connector_type, owner_source
from api.app.models.contracts import Fields
from api.app.models.db.owners import owner_sources
from api.app.models.errors import HubError
from api.app.services.consumers.management import revoke
from api.app.services.sources.connections import (
    catalog,
    observe,
    owned_source,
    scopes,
)

router = APIRouter(dependencies=[Depends(csrf)])


async def connection_fields(request: Request) -> dict[str, str]:
    try:
        body = await request.json()
    except (ValueError, UnicodeError) as exc:
        raise HubError("Expected a JSON object.") from exc
    if not isinstance(body, dict) or not all(isinstance(v, str) for v in body.values()):
        raise HubError("Expected named connection parameters with string values.")
    return body


class ConnectedSource(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    provider: str
    identity: str
    name: str
    status: str


@router.get("/account/connections/")
async def connections(request: Request, db: DB) -> list[ConnectedSource]:
    owner = await require_owner(request, db)
    entries = await db.scalars(owner_sources(owner.id))
    return [ConnectedSource.model_validate(source) for source in entries]


@router.get("/account/connectors/")
async def connectors(request: Request, db: DB) -> Fields:
    await require_owner(request, db)
    return {"connectors": catalog()}


@router.post("/account/connectors/{provider}/connect/")
async def connect(request: Request, db: DB, provider: str) -> Response:
    owner = await require_owner(request, db)
    connector = connector_type(provider)
    submitted = await connection_fields(request)
    method = submitted.pop("method", "")
    try:
        step = await start_connection(
            request, db, connector, owner.id, method, submitted, json_callback=True
        )
    except InvalidConnectionFields as exc:
        return JSONResponse({"error": str(exc), "fields": exc.errors}, 400)
    if isinstance(step, AuthorizationRedirect):
        return JSONResponse({"status": "redirect", "url": step.url})
    return JSONResponse(connection_status(step))


@router.post("/account/connections/{identifier}/disconnect/")
async def disconnect(request: Request, db: DB, identifier: UUID) -> JSONResponse:
    owner = await require_owner(request, db)
    instruction = await revoke(db, owner.id, "channel", identifier)
    return JSONResponse({"status": "disconnected", "instruction": instruction})


@router.api_route("/account/connections/{identifier}/", methods=["GET", "POST"])
async def challenge(request: Request, db: DB, identifier: UUID) -> Response:
    owner = await require_owner(request, db)
    source = await owned_source(db, owner.id, identifier)
    connector = owner_source(source, owner.id)
    answer = None
    if request.method == "POST":
        submitted = await connection_fields(request)
        if submitted.get("status", source.status) != source.status:
            raise HubError("The sign-in step has changed.", 409)
        answer = submitted.get("answer")
        if not answer:
            raise HubError("Enter a response to continue connecting.")
    step = await run_in_threadpool(connector.challenge, answer)
    return JSONResponse(
        {
            "connection_id": str(source.id),
            "status": step.status,
            "prompt": step.prompt,
            **({"qr_png": step.qr_png} if step.qr_png else {}),
            "secret": step.secret,
            "error": step.error or None,
            "account": {
                "id": connector.channel.identity,
                "name": connector.channel.name,
            }
            if step.status == "ready"
            else None,
            "actions": [op.id for op in connector.available_actions()],
            "events": list(connector.events),
        },
        headers={"Cache-Control": "no-store"},
    )


class ObservationSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    location: str
    enabled: bool


@router.api_route(
    "/account/connections/{identifier}/locations/", methods=["GET", "POST"]
)
async def locations(request: Request, db: DB, identifier: UUID) -> Response:
    owner = await require_owner(request, db)
    source = await owned_source(db, owner.id, identifier)
    if source.status not in ("ready", "sync_gap"):
        raise HubError("Connection unavailable.", 404)
    if request.method == "POST":
        selection = ObservationSelection.model_validate_json(await request.body())
        await observe(db, source, selection.location, selection.enabled)
        return JSONResponse(selection.model_dump(mode="json"))
    return JSONResponse(await scopes(db, source, owner.id))
