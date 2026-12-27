from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Request
from starlette.responses import RedirectResponse, Response

from api.app.apis.identity import DB, csrf, end_session, start_session
from api.app.models.errors import HubError
from api.app.services.accounts import register, sign_in
from frontend.pages import page

router = APIRouter(dependencies=[Depends(csrf)])


@router.api_route("/signup/", methods=["GET", "POST"])
@router.api_route("/login/", methods=["GET", "POST"])
async def login(request: Request, db: DB) -> Response:
    signup = request.url.path == "/signup/"
    if request.method == "GET":
        return page(request, "login.html", signup=signup)
    fields = await request.form()
    username = str(fields.get("username", ""))
    password = str(fields.get("password1" if signup else "password", ""))
    try:
        owner = (
            await register(db, username, password, str(fields.get("password2", "")))
            if signup
            else await sign_in(db, username, password)
        )
    except HubError as exc:
        return page(
            request,
            "login.html",
            signup=signup,
            error=str(exc),
            username=username,
            status=exc.status,
        )
    target = request.query_params.get("next", "/")
    parsed = urlsplit(target)
    if (
        parsed.scheme
        or parsed.netloc
        or not target.startswith("/")
        or target.startswith("//")
        or "\\" in target
    ):
        target = "/"
    response = RedirectResponse(target, 303)
    start_session(db, response, owner)
    await db.commit()
    return response


@router.post("/logout/")
async def logout(request: Request, db: DB) -> Response:
    response = RedirectResponse("/login/", 303)
    await end_session(request, db, response)
    return response
