from asyncio import create_task, gather, wait
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager

import structlog
from app.api.auth import log_denial, prepare_request
from app.api.auth import router as auth_router
from app.api.health import router as health_router
from app.api.live import router as live_router
from app.api.market_data import router as market_data_router
from app.api.opportunities import router as opportunities_router
from app.api.paper import router as paper_router
from app.api.risk import router as risk_router
from app.api.trading_modes import initialize_trading_mode
from app.api.trading_modes import router as trading_mode_router
from app.core.config import settings
from app.core.logging import configure_logging
from app.db.database import engine
from app.services.audit import SecurityReason
from app.services.trading_modes import (
    STARTUP_RESET_TIMEOUT_SECONDS,
    maintain_paper_api_lease,
)
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

configure_logging()
logger = structlog.get_logger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
    logger.info("application_starting", environment=settings.app_env)

    startup_reset = create_task(initialize_trading_mode())
    paper_lifetime = create_task(maintain_paper_api_lease(engine))
    try:
        # Database cancellation can finish after the reset deadline.
        completed, _ = await wait(
            (startup_reset,), timeout=STARTUP_RESET_TIMEOUT_SECONDS
        )
        if completed:
            startup_reset.result()
        yield
    finally:
        try:
            await startup_reset
        finally:
            paper_lifetime.cancel()
            await gather(paper_lifetime, return_exceptions=True)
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
app.include_router(trading_mode_router)
app.include_router(market_data_router)
app.include_router(opportunities_router)
app.include_router(risk_router)
app.include_router(paper_router)
app.include_router(live_router)
