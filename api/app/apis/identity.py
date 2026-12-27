"""Verify existing owner sessions and keep OAuth browser handoffs server-side."""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import string
import zlib
from datetime import timedelta
from typing import Annotated
from urllib.parse import urlencode

from fastapi import Depends, HTTPException, Request
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from api.app.config import LOCAL, PUBLIC_URL, now
from api.app.models.db.generated import Owner, OwnerSession
from api.app.models.db.session import database
from api.app.models.errors import HubError
from api.app.services.security import seal, unseal

DB = Annotated[AsyncSession, Depends(database)]
SESSION_COOKIE = "datahub_session"
CSRF_COOKIE = "csrftoken"
ALPHABET = string.ascii_letters + string.digits


def salted_digest(salt: str, message: str) -> bytes:
    # Django 5.2 SessionStore and AbstractBaseUser use separate salted HMAC keys.
    key = hashlib.sha256((salt + os.environ["DJANGO_SECRET_KEY"]).encode()).digest()
    return hmac.digest(key, message.encode(), "sha256")


def django_owner_session(encoded: str) -> dict[str, object]:
    signed, signature = encoded.rsplit(":", 1)
    expected = (
        base64.urlsafe_b64encode(
            salted_digest("django.contrib.sessions.SessionStoresigner", signed)
        )
        .decode()
        .rstrip("=")
    )
    if not secrets.compare_digest(expected, signature):
        raise ValueError("Invalid Django session signature")
    payload, _ = signed.rsplit(":", 1)
    raw = base64.urlsafe_b64decode(payload.lstrip(".") + "===")
    content = json.loads(zlib.decompress(raw) if payload.startswith(".") else raw)
    if not isinstance(content, dict):
        raise TypeError("Invalid Django session payload")
    return content


async def current_owner(request: Request, db: AsyncSession) -> Owner | None:
    key = request.cookies.get(SESSION_COOKIE) or request.cookies.get("sessionid", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,40}", key):
        return None
    encoded = await db.scalar(
        select(OwnerSession.session_data).where(
            OwnerSession.session_key == key, OwnerSession.expire_date > now()
        )
    )
    if not encoded:
        return None
    if request.cookies.get(SESSION_COOKIE):
        if not encoded.startswith("hub:"):
            return None
        state = unseal(encoded[4:])
    else:
        try:
            state = django_owner_session(encoded)
        except (ValueError, TypeError, zlib.error):
            return None
    identifier = state.get("_auth_user_id")
    if not isinstance(identifier, str) or not identifier.isdecimal():
        return None
    owner = await db.scalar(
        select(Owner).where(Owner.id == int(identifier), Owner.is_active)
    )
    if owner is None or not secrets.compare_digest(
        salted_digest(
            "django.contrib.auth.models.AbstractBaseUser.get_session_auth_hash",
            owner.password,
        ).hex(),
        str(state.get("_auth_user_hash", "")),
    ):
        return None
    return owner


async def require_owner(request: Request, db: AsyncSession) -> Owner:
    owner = await current_owner(request, db)
    if owner is None:
        if request.url.path.startswith("/account/"):
            raise HubError("Требуется вход владельца.", 401)
        target = request.url.path + (
            "?" + request.url.query if request.url.query else ""
        )
        raise HTTPException(
            303, headers={"Location": "/login/?" + urlencode({"next": target})}
        )
    return owner


def start_session(db: AsyncSession, response: Response, owner: Owner) -> None:
    key = secrets.token_urlsafe(30)
    state = {
        "_auth_user_id": str(owner.id),
        "_auth_user_hash": salted_digest(
            "django.contrib.auth.models.AbstractBaseUser.get_session_auth_hash",
            owner.password,
        ).hex(),
    }
    db.add(
        OwnerSession(
            session_key=key,
            session_data="hub:" + seal(state),
            expire_date=now() + timedelta(days=14),
        )
    )
    response.set_cookie(
        CSRF_COOKIE,
        "".join(secrets.choice(ALPHABET) for _ in range(32)),
        secure=not LOCAL,
        samesite="lax",
    )
    response.set_cookie(
        SESSION_COOKIE,
        key,
        max_age=14 * 86400,
        secure=not LOCAL,
        httponly=True,
        samesite="lax",
    )


async def end_session(request: Request, db: AsyncSession, response: Response) -> None:
    names = (SESSION_COOKIE, "sessionid")
    keys = [request.cookies.get(name, "") for name in names]
    await db.execute(delete(OwnerSession).where(OwnerSession.session_key.in_(keys)))
    await db.commit()
    for name in names:
        response.delete_cookie(name)


async def csrf(request: Request) -> None:
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return
    origin = request.headers.get("origin")
    if origin and origin != PUBLIC_URL:
        raise HubError("Недопустимый Origin формы.", 403)
    if (
        not LOCAL
        and not origin
        and not request.headers.get("referer", "").startswith(PUBLIC_URL + "/")
    ):
        raise HubError("Не удалось подтвердить источник формы.", 403)
    expected = request.cookies.get(CSRF_COOKIE, "")
    token = request.headers.get("x-csrftoken", "")
    if not token and "application/x-www-form-urlencoded" in request.headers.get(
        "content-type", ""
    ):
        token = str((await request.form()).get("csrfmiddlewaretoken", ""))
    if re.fullmatch(r"[A-Za-z0-9]{64}", token):
        token = "".join(
            ALPHABET[ALPHABET.index(c) - ALPHABET.index(m)]
            for m, c in zip(token[:32], token[32:])
        )
    if (
        not token.isascii()
        or not re.fullmatch(r"[A-Za-z0-9]{32}", expected)
        or not secrets.compare_digest(expected, token)
    ):
        raise HubError("Обновите страницу для подтверждения формы.", 403)
