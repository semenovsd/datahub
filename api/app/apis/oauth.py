import base64
import hashlib
import re
import secrets
from datetime import timedelta

from fastapi import APIRouter, Request
from sqlalchemy import select
from starlette.responses import JSONResponse, Response

from api.app.apis.identity import DB
from api.app.config import PUBLIC_URL, now
from api.app.models.contracts import Fields
from api.app.models.db.generated import Consumer, Credential
from api.app.services.consumers.credentials import issue
from api.app.services.security import digest

router = APIRouter()


@router.get("/.well-known/oauth-authorization-server")
async def metadata() -> Fields:
    return {
        "issuer": PUBLIC_URL,
        "authorization_endpoint": PUBLIC_URL + "/oauth/authorize",
        "token_endpoint": PUBLIC_URL + "/oauth/token",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": ["hub"],
        "code_challenge_methods_supported": ["S256"],
    }


@router.post("/oauth/token")
async def token(request: Request, db: DB) -> Response:
    fields = await request.form()
    kind = {"authorization_code": "code", "refresh_token": "refresh"}.get(
        str(fields.get("grant_type", ""))
    )
    if not kind:
        return JSONResponse({"error": "unsupported_grant_type"}, 400)
    token_hash = digest(
        str(fields.get("code" if kind == "code" else "refresh_token", ""))
    )
    grant = await db.scalar(
        select(Credential)
        .join(Consumer)
        .where(
            Credential.kind == kind,
            Credential.token_hash == token_hash,
            Consumer.active,
            Credential.expires > now(),
        )
        .with_for_update()
    )
    invalid = JSONResponse({"error": "invalid_grant"}, 400)
    if (
        not grant
        or str(grant.integration_id) != fields.get("client_id")
        or fields.get("resource", grant.resource) != grant.resource
    ):
        return invalid
    if kind == "code":
        verifier = str(fields.get("code_verifier", ""))
        if not re.fullmatch(r"[a-zA-Z0-9._~-]{43,128}", verifier):
            return invalid
        encoded = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        if fields.get(
            "redirect_uri"
        ) != grant.redirect_uri or not secrets.compare_digest(grant.challenge, encoded):
            return invalid
    await db.delete(grant)
    access = issue(db, grant.integration_id, "access", timedelta(minutes=30))
    refresh = issue(db, grant.integration_id, "refresh", timedelta(days=30))
    await db.commit()
    return JSONResponse(
        {
            "access_token": access,
            "token_type": "Bearer",
            "expires_in": 1800,
            "refresh_token": refresh,
            "scope": "hub",
        },
        headers={"Cache-Control": "no-store"},
    )
