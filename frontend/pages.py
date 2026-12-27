import secrets
from pathlib import Path

from fastapi import Request
from fastapi.templating import Jinja2Templates
from starlette.responses import HTMLResponse

from api.app.apis.identity import ALPHABET, CSRF_COOKIE
from api.app.config import LOCAL, PUBLIC_URL
from api.app.interfaces.sources.registry import CONNECTORS

ROOT = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=ROOT / "templates")
MAIL_FOLDERS = {
    "INBOX": "Входящие",
    "SENT": "Отправленные",
    "DRAFT": "Черновики",
    "STARRED": "Помеченные",
    "IMPORTANT": "Важные",
    "TRASH": "Корзина",
    "SPAM": "Спам",
    "UNREAD": "Непрочитанные",
    "CATEGORY_SOCIAL": "Соцсети",
    "CATEGORY_PROMOTIONS": "Промоакции",
    "CATEGORY_PERSONAL": "Личные",
    "CATEGORY_UPDATES": "Оповещения",
    "CATEGORY_FORUMS": "Форумы",
}


def folder_label(label: str) -> str:
    return f"{MAIL_FOLDERS[label]} · {label}" if label in MAIL_FOLDERS else label


templates.env.filters["folder"] = folder_label
templates.env.globals["operation_names"] = {
    action.id: action.label
    for provider in CONNECTORS.values()
    for action in provider.actions
}
templates.env.globals["assets"] = {
    path.name: f"/static/hub/{path.name}?v={path.stat().st_mtime_ns}"
    for path in (ROOT / "static").iterdir()
    if path.suffix in (".css", ".js")
}


def page(
    request: Request, template: str, *, status: int = 200, **context: object
) -> HTMLResponse:
    token = request.cookies.get(CSRF_COOKIE) or "".join(
        secrets.choice(ALPHABET) for _ in range(32)
    )
    response = templates.TemplateResponse(
        request=request,
        name=template,
        context={"csrf_token": token, "origin": PUBLIC_URL, **context},
        status_code=status,
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "same-origin",
            "X-Frame-Options": "DENY",
        },
    )
    if CSRF_COOKIE not in request.cookies:
        response.set_cookie(CSRF_COOKIE, token, secure=not LOCAL, samesite="lax")
    return response
