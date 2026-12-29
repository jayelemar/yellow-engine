import asyncio
from unittest.mock import AsyncMock, Mock, patch

import pytest
from app.worker import run_worker


@pytest.mark.asyncio
async def test_worker_disposes_database_engine_on_shutdown() -> None:
    mock_engine = Mock()
    mock_engine.dispose = AsyncMock()
    client = Mock()
    client.close = AsyncMock()
    entered = asyncio.Event()

    async def run(_):
        entered.set()
        await asyncio.Event().wait()

    with (
        patch("app.worker.engine", mock_engine),
        patch("app.worker.BinanceMarketClient", return_value=client),
        patch("app.worker.MarketWorker.run", side_effect=run),
    ):
        worker_task = asyncio.create_task(run_worker())
        await asyncio.wait_for(entered.wait(), timeout=1)
        worker_task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await worker_task

    client.close.assert_awaited_once()
    mock_engine.dispose.assert_awaited_once()
