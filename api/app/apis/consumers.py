"""Owner API for issuing and revoking consumer identities."""

from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict

from api.app.apis.identity import DB, csrf, require_owner
from api.app.models.db.owners import owner_consumers
from api.app.services.consumers.management import create_consumer, revoke


class ConsumerRegistration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    redirect_uri: str = ""


class ConsumerInfo(ConsumerRegistration):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    revision: int


class IssuedConsumer(ConsumerInfo):
    service_token: str


router = APIRouter(prefix="/account/consumers", dependencies=[Depends(csrf)])


@router.get("/")
async def consumers(request: Request, db: DB) -> list[ConsumerInfo]:
    owner = await require_owner(request, db)
    entries = await db.scalars(owner_consumers(owner.id))
    return [ConsumerInfo.model_validate(entry) for entry in entries]


@router.post("/", status_code=201)
async def register(
    request: Request, db: DB, registration: ConsumerRegistration, response: Response
) -> IssuedConsumer:
    owner = await require_owner(request, db)
    consumer, token = await create_consumer(
        db, owner.id, registration.name, registration.redirect_uri
    )
    response.headers["Cache-Control"] = "no-store"
    return IssuedConsumer(
        **ConsumerInfo.model_validate(consumer).model_dump(), service_token=token
    )


@router.delete("/{identifier}/", status_code=204)
async def revoke_consumer(request: Request, db: DB, identifier: UUID) -> Response:
    owner = await require_owner(request, db)
    await revoke(db, owner.id, "integration", identifier)
    return Response(status_code=204)
