from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import structlog
from app.api.health import router as health_router
from app.core.config import settings
from app.core.logging import configure_logging
from app.db.database import engine
from fastapi import FastAPI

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
    debug=settings.app_debug,
    lifespan=lifespan,
)

app.include_router(health_router)
