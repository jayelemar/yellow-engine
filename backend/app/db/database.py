from app.core.config import settings
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine


def create_database_engine() -> AsyncEngine:
    if settings.database_url is None:
        raise RuntimeError(
            "DATABASE_URL must be configured before starting the application."
        )

    return create_async_engine(
        settings.database_url.get_secret_value(),
        pool_pre_ping=True,
    )


engine = create_database_engine()
