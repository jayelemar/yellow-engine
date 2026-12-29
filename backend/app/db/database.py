from app.core.config import settings
from app.db.urls import local_postgres_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine


def create_database_engine() -> AsyncEngine:
    return create_async_engine(
        local_postgres_url(settings.database_url, "DATABASE_URL", "yellow_runtime"),
        pool_pre_ping=True,
        hide_parameters=True,
        connect_args={"timeout": 5},
    )


engine = create_database_engine()
