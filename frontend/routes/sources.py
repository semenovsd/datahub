from uuid import UUID

from fastapi import APIRouter, Depends, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, RedirectResponse, Response

from api.app.apis.identity import DB, csrf, require_owner
from api.app.apis.source_authorization import (
    connection_status,
    consume_handoff,
    start_connection,
)
from api.app.config import PUBLIC_URL
from api.app.interfaces.sources.connector import (
    AuthorizationRedirect,
    InvalidConnectionFields,
)
from api.app.interfaces.sources.registry import connector_type, owner_source
from api.app.models.errors import HubError, ProviderRejected
from api.app.services.sources.connections import (
    describe_method,
    observe,
    owned_source,
    scopes,
)
from frontend.pages import page

router = APIRouter(dependencies=[Depends(csrf)])


@router.api_route("/connect/{provider}/", methods=["GET", "POST"])
@router.get("/connect/{provider}/authorize")
async def connect(request: Request, db: DB, provider: str) -> Response:
    owner = await require_owner(request, db)
    cls = connector_type(provider)
    method_id = request.query_params.get("method")
    if request.url.path.endswith("/authorize"):
        method_id = method_id or "oauth"
    if method_id is None and len(cls.methods) > 1:
        return page(
            request,
            "connect.html",
            user=owner,
            provider=cls.label,
            methods=[describe_method(cls, m) for m in cls.methods],
        )
    method = cls.connection_method(
        method_id if method_id is not None else cls.methods[0].id
    )
    if request.url.path.endswith("/authorize") and not method.redirect:
        raise HubError("This connection method does not use OAuth.")
    display = describe_method(cls, method)
    if request.method == "GET" and not method.redirect:
        return page(
            request,
            "connect_fields.html",
            user=owner,
            provider=cls.label,
            fields=display["fields"],
        )
    if request.method == "GET" and method.redirect and not cls.configured(method.id):
        if owner.is_staff:
            return page(
                request,
                "source_setup.html",
                user=owner,
                provider=cls.label,
                env_prefix=cls.id.upper(),
                callback=f"{PUBLIC_URL}/connect/{cls.id}/callback",
                mail_registration=cls.registration_url,
                status=503,
            )
        raise HubError(f"OAuth access for {cls.label} is currently unavailable.", 503)
    submitted: dict[str, str] = {}
    if request.method == "POST":
        form = await request.form()
        submitted = {
            name: str(field)
            for name, field in form.items()
            if name != "csrfmiddlewaretoken"
        }
    try:
        step = await start_connection(
            request, db, cls, owner.id, method.id, submitted, json_callback=False
        )
    except InvalidConnectionFields as exc:
        return page(
            request,
            "connect_fields.html",
            user=owner,
            provider=cls.label,
            fields=display["fields"],
            errors=exc.errors,
            values=submitted,
            status=400,
        )
    if isinstance(step, AuthorizationRedirect):
        return RedirectResponse(step.url, 303)
    return RedirectResponse(
        "/" if step.status == "ready" else f"/connect/channel/{step.id}/", 303
    )


@router.get("/connect/{provider}/callback")
async def callback(request: Request, db: DB, provider: str) -> Response:
    owner = await require_owner(request, db)
    cls = connector_type(provider)
    binding = await consume_handoff(request, db, owner.id, provider)
    if request.query_params.get("error") == "access_denied":
        if binding["json"]:
            return JSONResponse({"status": "cancelled"})
    else:
        code = request.query_params.get("code")
        if not code or request.query_params.get("error"):
            raise HubError(f"{cls.label} did not return an authorization code.")
        source = await run_in_threadpool(
            cls.complete_redirect,
            owner.id,
            str(binding["method"]),
            code,
            str(binding["verifier"]),
        )
        db.add(source)
        await db.commit()
        if binding["json"]:
            return JSONResponse(connection_status(source))
    return RedirectResponse(
        f"/connect/finished/{binding['popup']}/" if binding["popup"] else "/", 303
    )


@router.get("/connect/finished/{window_id}/")
async def popup_finished(request: Request, db: DB, window_id: UUID) -> Response:
    return page(
        request,
        "source_popup_return.html",
        user=await require_owner(request, db),
        window_id=window_id,
    )


@router.api_route("/connect/channel/{identifier}/", methods=["GET", "POST"])
@router.api_route("/telegram/{identifier}/", methods=["GET", "POST"])
async def challenge(request: Request, db: DB, identifier: UUID) -> Response:
    owner = await require_owner(request, db)
    source = await owned_source(db, owner.id, identifier)
    connector = owner_source(source, owner.id)
    answer = None
    if request.method == "POST":
        submitted = await request.form()
        if submitted.get("status", source.status) != source.status:
            return RedirectResponse(f"/connect/channel/{identifier}/", 303)
        answer = str(submitted.get("answer", ""))
        if not answer:
            raise HubError("Enter a response to continue connecting.")
    try:
        step = await run_in_threadpool(connector.challenge, answer)
    except ProviderRejected as exc:
        return page(
            request,
            "connection_challenge.html",
            user=owner,
            channel=source,
            step=await run_in_threadpool(connector.challenge),
            error=str(exc),
            status=exc.status,
        )
    if step.status == "ready" or answer is not None:
        return RedirectResponse(
            "/" if step.status == "ready" else f"/connect/channel/{identifier}/", 303
        )
    response = page(
        request, "connection_challenge.html", user=owner, channel=source, step=step
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.api_route("/channels/{identifier}/locations/", methods=["GET", "POST"])
@router.api_route("/telegram/{identifier}/chats/", methods=["GET", "POST"])
async def locations(request: Request, db: DB, identifier: UUID) -> Response:
    owner = await require_owner(request, db)
    source = await owned_source(db, owner.id, identifier)
    if source.status not in ("ready", "sync_gap"):
        raise HubError("Connection unavailable.", 404)
    if request.method == "POST":
        form = await request.form()
        await observe(
            db,
            source,
            str(form.get("location", "")),
            form.get("enabled") == "true",
        )
        return RedirectResponse(f"/channels/{source.id}/locations/", 303)
    source_scopes = await scopes(db, source, owner.id)
    return page(
        request,
        "channel_locations.html",
        user=owner,
        channel=source,
        scopes=source_scopes["locations"],
        mail=connector_type(source.provider).family == "mail",
    )
