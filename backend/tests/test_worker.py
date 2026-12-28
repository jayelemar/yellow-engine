import asyncio
from unittest.mock import AsyncMock, Mock, patch

import pytest
from app.worker import run_worker


@pytest.mark.asyncio
async def test_worker_disposes_database_engine_on_shutdown() -> None:
    mock_engine = Mock()
    mock_engine.dispose = AsyncMock()

    with patch("app.worker.engine", mock_engine):
        worker_task = asyncio.create_task(run_worker())

        # Allow the worker to start and enter its wait state.
        await asyncio.sleep(0)

        worker_task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await worker_task

    mock_engine.dispose.assert_awaited_once()
