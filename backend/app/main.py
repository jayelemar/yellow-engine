from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager

import structlog
from app.api.auth import log_denial, prepare_request
from app.api.auth import router as auth_router
from app.api.health import router as health_router
from app.core.config import settings
from app.core.logging import configure_logging
from app.db.database import engine
from app.services.audit import SecurityReason
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

configure_logging()
logger = structlog.get_logger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
    logger.info("application_starting", environment=settings.app_env)

    try:
        yield
    finally:
        await engine.dispose()
        logger.info("application_stopped")


app = FastAPI(
    title=settings.app_name,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)


@app.middleware("http")
async def local_boundary(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    if not prepare_request(request):
        if request.scope["path"].startswith("/api/"):
            await log_denial(request, SecurityReason.UNTRUSTED_HOST)
        response = JSONResponse({"detail": "Request forbidden"}, status_code=403)
    else:
        response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


app.include_router(health_router)
app.include_router(auth_router)
