from fastapi import APIRouter, Depends, Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from api.app.apis.identity import DB, csrf, require_owner
from api.app.models.db.catalog import consumer_sources
from api.app.services.consumers.authorization import consent_consumer, finish_consent
from frontend.pages import page

router = APIRouter()


@router.api_route(
    "/oauth/authorize", methods=["GET", "POST"], dependencies=[Depends(csrf)]
)
async def authorize(request: Request, db: DB) -> Response:
    owner = await require_owner(request, db)
    consumer = await consent_consumer(db, owner.id, request.query_params)
    if consumer is None:
        return JSONResponse({"error": "invalid_request"}, 400)
    if request.method == "GET":
        sources = (await db.scalars(consumer_sources(consumer))).all()
        return page(
            request, "consent.html", consumer=consumer, sources=sources, user=owner
        )
    approved = (await request.form()).get("decision") == "allow"
    callback = await finish_consent(db, consumer, request.query_params, approved)
    return RedirectResponse(callback, 303)
