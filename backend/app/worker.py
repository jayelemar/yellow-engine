import asyncio

import structlog
from app.core.config import settings
from app.core.logging import configure_logging
from app.core.market_constants import MARKET_SETTINGS
from app.db.database import engine
from app.services.binance_market import BinanceMarketClient
from app.services.market_worker import MarketWorker


async def run_worker() -> None:
    logger = structlog.get_logger(__name__)

    logger.info(
        "worker_starting",
        environment=settings.app_env,
    )

    client = BinanceMarketClient()
    try:
        await MarketWorker(client, MARKET_SETTINGS).run(engine)
    finally:
        try:
            await client.close()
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
