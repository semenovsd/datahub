from uuid import UUID

from fastapi import APIRouter, Depends, Request
from starlette.responses import RedirectResponse, Response

from api.app.apis.identity import DB, csrf, require_owner
from api.app.interfaces.sources.registry import connector_type
from api.app.models.contracts import EVENT
from api.app.models.db.owners import (
    owned_consumer,
    owner_audit,
    owner_commands,
    owner_consumers,
    owner_deliveries,
    owner_policies,
    owner_sources,
    owner_subscriptions,
)
from api.app.services.consumers.management import create_consumer, revoke
from api.app.services.consumers.requests import provider_operation
from api.app.services.events import subscription_locations, subscriptions
from api.app.services.policies.editor import consumer_rights
from api.app.services.sources.connections import catalog, owned_source
from frontend.pages import page

router = APIRouter(dependencies=[Depends(csrf)])


@router.get("/")
async def home(request: Request, db: DB) -> Response:
    owner = await require_owner(request, db)
    sources = await db.scalars(owner_sources(owner.id))
    providers = catalog()
    return page(
        request,
        "home.html",
        user=owner,
        providers=providers,
        labels={p["id"]: p["label"] for p in providers},
        channels=sources.all(),
    )


@router.get("/integrations/")
async def agents(request: Request, db: DB) -> Response:
    owner = await require_owner(request, db)
    consumers = await db.scalars(owner_consumers(owner.id))
    return page(request, "agents.html", user=owner, integrations=consumers.all())


@router.get("/access/", name="access")
@router.get("/subscriptions/", name="subscriptions")
async def agent_sources(
    request: Request, db: DB, agent: UUID | None = None
) -> Response:
    owner = await require_owner(request, db)
    section = request.scope["route"].name
    sources = (await db.scalars(owner_sources(owner.id))).all()
    consumers = (await db.scalars(owner_consumers(owner.id))).all()
    selected = next(
        (entry for entry in consumers if entry.id == agent),
        consumers[0] if consumers else None,
    )
    context: dict[str, object] = {}
    if selected:
        policies = (await db.scalars(owner_policies(owner.id, selected.id))).all()
        context["policies"] = {p.source_id: p for p in policies}
        context["rights"] = await consumer_rights(db, selected.id, policies)
        if section == "subscriptions":
            rows = await db.execute(owner_subscriptions(owner.id, selected.id))
            context.update(subscriptions=rows.all(), event=EVENT)
    return page(
        request,
        f"{section}.html",
        user=owner,
        selected=selected,
        labels={p["id"]: p["label"] for p in catalog()},
        channels=sources,
        integrations=consumers,
        **context,
    )


@router.get("/activity/")
async def activity(request: Request, db: DB, view: str = "requests") -> Response:
    owner = await require_owner(request, db)
    queries = {
        "requests": owner_audit,
        "commands": owner_commands,
        "deliveries": owner_deliveries,
    }
    if view not in queries:
        view = "requests"
    records = await db.scalars(queries[view](owner.id))
    return page(request, "activity.html", user=owner, view=view, records=records.all())


@router.api_route("/integrations/new/", methods=["GET", "POST"])
async def new_consumer(request: Request, db: DB) -> Response:
    owner = await require_owner(request, db)
    if request.method == "GET":
        return page(request, "consumer_form.html", user=owner)
    form = await request.form()
    consumer, token = await create_consumer(
        db, owner.id, str(form.get("name", "")), str(form.get("redirect_uri", ""))
    )
    return page(
        request, "integration.html", user=owner, integration=consumer, token=token
    )


@router.post("/revoke/{kind}/{identifier}/")
async def revoke_access(
    request: Request, db: DB, identifier: UUID, kind: str, agent: UUID | None = None
) -> Response:
    owner = await require_owner(request, db)
    instruction = await revoke(db, owner.id, kind, identifier)
    if instruction:
        return page(request, "revoked.html", user=owner, instruction=instruction)
    target = {
        "channel": "/",
        "integration": "/integrations/",
        "policy": "/access/",
        "grant": "/access/",
        "subscription": "/subscriptions/",
    }[kind]
    if agent and kind in ("policy", "grant", "subscription"):
        target += f"?agent={agent}"
    return RedirectResponse(target, 303)


@router.api_route(
    "/integrations/{consumer_id}/channels/{source_id}/subscribe/",
    methods=["GET", "POST"],
)
async def subscribe(
    request: Request, db: DB, consumer_id: UUID, source_id: UUID
) -> Response:
    owner = await require_owner(request, db)
    consumer = await owned_consumer(db, owner.id, consumer_id)
    if request.method == "POST":
        form = await request.form()
        await provider_operation(
            consumer.id,
            subscriptions,
            "events/subscribe",
            {
                "name": EVENT,
                "arguments": {
                    "connection_id": str(source_id),
                    "location": str(form.get("location", "")),
                },
                "delivery": {
                    "mode": "webhook",
                    "url": str(form.get("callback", "")),
                    "secret": str(form.get("secret", "")),
                },
            },
        )
        return RedirectResponse(f"/subscriptions/?agent={consumer.id}", 303)
    channel = await owned_source(db, owner.id, source_id)
    choices = await provider_operation(consumer.id, subscription_locations, source_id)
    return page(
        request,
        "subscription.html",
        user=owner,
        consumer=consumer,
        channel=channel,
        locations=choices,
        mail=connector_type(channel.provider).family == "mail",
    )
