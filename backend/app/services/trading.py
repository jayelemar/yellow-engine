from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum

from app.models.schema import app_settings
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine


class Environment(StrEnum):
    PAPER = "paper"
    LIVE = "live"


class OperationMode(StrEnum):
    MANUAL = "manual"
    AUTOMATED = "automated"


@dataclass(frozen=True)
class TradingSettings:
    environment: Environment
    operation_mode: OperationMode


async def read_trading_settings(connection: AsyncConnection) -> TradingSettings:
    result = await connection.execute(
        select(app_settings.c.environment, app_settings.c.operation_mode).where(
            app_settings.c.id == 1
        )
    )
    environment, mode = result.one()
    return TradingSettings(Environment(environment), OperationMode(mode))


async def set_trading_environment(
    connection: AsyncConnection, environment: Environment
) -> None:
    await connection.execute(
        text("SELECT set_config('yellow.environment', :environment, true)"),
        {"environment": Environment(environment).value},
    )


@asynccontextmanager
async def trading_transaction(
    engine: AsyncEngine, environment: Environment
) -> AsyncIterator[AsyncConnection]:
    async with engine.begin() as connection:
        await set_trading_environment(connection, environment)
        yield connection
