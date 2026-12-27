from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from pydantic import ValidationError
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from api.app import config
from api.app.apis import agents, consumers, oauth, policies, sources
from api.app.models.db.session import async_engine
from api.app.models.errors import HubError


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    try:
        async with agents.transport.run():
            yield
    finally:
        await async_engine.dispose()


app = FastAPI(
    title="Data Hub", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
)
app.add_middleware(
    TrustedHostMiddleware, allowed_hosts=[urlsplit(config.PUBLIC_URL).hostname]
)
for router in (
    oauth.router,
    sources.router,
    consumers.router,
    policies.router,
    agents.router,
):
    app.include_router(router)
app.router.routes.append(Route("/mcp", agents.MCP(), methods=["GET", "POST", "DELETE"]))


@app.exception_handler(HubError)
async def error(request: Request, exc: HubError) -> Response:
    return JSONResponse({"error": str(exc)}, status_code=exc.status)


@app.exception_handler(ValidationError)
async def validation(request: Request, exc: ValidationError) -> Response:
    return await error(request, HubError.from_validation(exc))
