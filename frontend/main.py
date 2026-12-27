"""Server-rendered owner portal."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from pydantic import ValidationError
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import HTMLResponse
from starlette.staticfiles import StaticFiles

from api.app.config import PUBLIC_URL
from api.app.models.db.session import async_engine
from api.app.models.errors import HubError
from frontend.pages import ROOT, page
from frontend.routes import accounts, consent, policies, portal, sources


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    try:
        yield
    finally:
        await async_engine.dispose()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=[urlsplit(PUBLIC_URL).hostname])
for router in (
    accounts.router,
    portal.router,
    sources.router,
    policies.router,
    consent.router,
):
    app.include_router(router)
app.mount("/static/hub", StaticFiles(directory=ROOT / "static"), name="portal-static")


@app.exception_handler(HubError)
async def error(request: Request, exc: HubError) -> HTMLResponse:
    return page(request, "error.html", reason=str(exc), status=exc.status)


@app.exception_handler(ValidationError)
async def validation(request: Request, exc: ValidationError) -> HTMLResponse:
    return await error(request, HubError.from_validation(exc))
