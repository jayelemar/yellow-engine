import asyncio

import structlog
from app.core.config import settings
from app.core.logging import configure_logging
from app.db.database import engine


async def run_worker() -> None:
    logger = structlog.get_logger(__name__)

    logger.info(
        "worker_starting",
        environment=settings.app_env,
    )

    try:
        # Worker task processing will be implemented in a later phase.
        await asyncio.Event().wait()
    finally:
        await engine.dispose()
        logger.info("worker_stopped")


def main() -> None:
    configure_logging()

    try:
        asyncio.run(run_worker())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
