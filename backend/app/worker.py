import asyncio

import structlog
from app.core.config import settings
from app.core.logging import configure_logging
from app.core.market_constants import MARKET_SETTINGS
from app.db.database import engine
from app.services.binance_market import BinanceMarketClient
from app.services.binance_spot import SpotClient
from app.services.live_worker import run_live_worker
from app.services.market_worker import MarketWorker


async def run_worker() -> None:
    logger = structlog.get_logger(__name__)

    logger.info(
        "worker_starting",
        environment=settings.app_env,
    )

    client = BinanceMarketClient()
    spot = SpotClient.configured(settings)
    try:
        market = MarketWorker(client, MARKET_SETTINGS)
        if spot is None:
            await market.run(engine)
        else:
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(market.run(engine))
                tasks.create_task(run_live_worker(engine, spot))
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
