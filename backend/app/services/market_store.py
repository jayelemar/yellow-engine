from __future__ import annotations

from asyncio import Lock
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Literal

import structlog
from app.models.schema import (
    market_candle_progress,
    market_candles,
    market_instruments,
    market_observations,
    market_pair_status,
    market_universes,
    market_worker_status,
)
from app.services.market_rules import Candle, Instrument
from pydantic import BaseModel
from sqlalchemy import and_, func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

if TYPE_CHECKING:
    from app.services.market_ingestion import Trade

WORKER_LOCK = 51731904
WORKER_STALE_AFTER = timedelta(seconds=15)
PAIR_STALE_AFTER = timedelta(seconds=30)
ConnectionState = Literal["starting", "connected", "reconnecting", "stale"]


class ScannerPublicationExpired(Exception):
    """Discard analysis that expired during its savepoint."""


class PublishedPair(BaseModel):
    symbol: str
    base_asset: str
    average_quote_volume: str
    rank: int


class PairStatus(PublishedPair):
    favorite: bool
    available: bool
    reason: str | None
    observed_at: datetime | None


class ScannerStatus(BaseModel):
    connection: ConnectionState
    published_at: datetime | None
    refresh_due: bool
    updated_at: datetime | None
    pairs: list[PairStatus]


def utc_from_ms(value: int) -> datetime:
    return datetime.fromtimestamp(value / 1000, tz=UTC)


def epoch_ms(value: datetime) -> int:
    return int(value.timestamp() * 1000)


@asynccontextmanager
async def market_writer(engine: AsyncEngine) -> AsyncIterator[MarketWriter | None]:
    # Use the same physical connection for the lease and every worker write.
    # Leaving a closed or canceled session in the pool must not retain its lease.
    async with engine.connect() as connection:
        try:
            async with connection.begin():
                acquired = bool(
                    await connection.scalar(
                        text("SELECT pg_try_advisory_lock(:key)"), {"key": WORKER_LOCK}
                    )
                )
        except BaseException:
            await connection.invalidate()
            raise
        if not acquired:
            yield None
            return
        try:
            yield MarketWriter(connection)
        finally:
            if not connection.invalidated:
                try:
                    async with connection.begin():
                        await connection.execute(
                            text("SELECT pg_advisory_unlock(:key)"),
                            {"key": WORKER_LOCK},
                        )
                except BaseException:
                    await connection.invalidate()
                    raise


class MarketWriter:
    def __init__(self, connection: AsyncConnection) -> None:
        self.connection = connection
        self.lock = Lock()

    @asynccontextmanager
    async def transaction(
        self, *, repeatable_read: bool = False
    ) -> AsyncIterator[AsyncConnection]:
        async with self.lock:
            if self.connection.invalidated:
                raise OSError("Market data writer connection lost")
            async with self.connection.begin():
                if repeatable_read:
                    await self.connection.execute(
                        text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                    )
                yield self.connection

    async def instruments(self, instruments: list[Instrument]) -> dict[str, int]:
        if not instruments:
            return {}
        rows = [
            {
                "symbol": row.symbol,
                "base_asset": row.base_asset,
                "quote_asset": row.quote_asset,
            }
            for row in instruments
        ]
        async with self.transaction() as db:
            statement = insert(market_instruments).on_conflict_do_nothing(
                index_elements=[market_instruments.c.symbol]
            )
            await db.execute(statement, rows)
            stored = (
                await db.execute(
                    select(market_instruments).where(
                        market_instruments.c.symbol.in_(
                            [row.symbol for row in instruments]
                        )
                    )
                )
            ).all()
            identities = {row.symbol: row for row in stored}
            for instrument in instruments:
                existing = identities[instrument.symbol]
                if (existing.base_asset, existing.quote_asset) != (
                    instrument.base_asset,
                    instrument.quote_asset,
                ):
                    raise ValueError("Binance instrument identity changed")
            return {row.symbol: row.id for row in stored}

    async def latest_universe(self) -> tuple[date | None, list[PublishedPair]]:
        async with self.transaction() as db:
            row = (
                await db.execute(
                    select(market_universes)
                    .order_by(market_universes.c.utc_date.desc())
                    .limit(1)
                )
            ).first()
        if row is None:
            return None, []
        return row.utc_date, [PublishedPair.model_validate(pair) for pair in row.pairs]

    async def publish(
        self, utc_date: date, pairs: list[PublishedPair], evidence: dict
    ) -> bool:
        async with self.transaction() as db:
            latest = await db.scalar(
                select(market_universes.c.utc_date)
                .order_by(market_universes.c.utc_date.desc())
                .limit(1)
            )
            if latest is not None and latest >= utc_date:
                return False
            result = await db.execute(
                insert(market_universes)
                .values(
                    utc_date=utc_date,
                    pairs=[pair.model_dump() for pair in pairs],
                    evidence=evidence,
                )
                .on_conflict_do_nothing()
            )
            return result.rowcount == 1

    async def candle_history(
        self, instrument_id: int, interval: str, start_ms: int, end_ms: int
    ) -> list[Candle]:
        async with self.transaction() as db:
            rows = (
                await db.execute(
                    select(market_candles)
                    .where(
                        market_candles.c.instrument_id == instrument_id,
                        market_candles.c.interval == interval,
                        market_candles.c.opened_at >= utc_from_ms(start_ms),
                        market_candles.c.opened_at < utc_from_ms(end_ms),
                    )
                    .order_by(market_candles.c.opened_at)
                )
            ).all()
        return [
            Candle(
                epoch_ms(row.opened_at),
                row.open,
                row.high,
                row.low,
                row.close,
                row.volume,
                row.quote_volume,
                row.taker_buy_quote,
            )
            for row in rows
        ]

    async def oldest_daily_candle(self, instrument_id: int) -> int | None:
        async with self.transaction() as db:
            result = await db.scalar(
                select(market_candles.c.opened_at)
                .where(
                    market_candles.c.instrument_id == instrument_id,
                    market_candles.c.interval == "1d",
                    market_candles.c.volume > 0,
                )
                .order_by(market_candles.c.opened_at)
                .limit(1)
            )
        return None if result is None else epoch_ms(result)

    async def save_candles(
        self, instrument_id: int, interval: str, candles: Iterable[Candle]
    ) -> None:
        rows = [
            {
                "instrument_id": instrument_id,
                "interval": interval,
                "opened_at": utc_from_ms(candle.open_ms),
                "open": candle.open,
                "high": candle.high,
                "low": candle.low,
                "close": candle.close,
                "volume": candle.volume,
                "quote_volume": candle.quote_volume,
                "taker_buy_quote": candle.taker_buy_quote,
            }
            for candle in candles
        ]
        if rows:
            async with self.transaction() as db:
                statement = insert(market_candles)
                await db.execute(
                    statement.on_conflict_do_update(
                        index_elements=list(market_candles.primary_key.columns),
                        set_={"taker_buy_quote": statement.excluded.taker_buy_quote},
                        where=and_(
                            market_candles.c.taker_buy_quote.is_(None),
                            statement.excluded.taker_buy_quote.is_not(None),
                            market_candles.c.quote_volume
                            == statement.excluded.quote_volume,
                        ),
                    ),
                    rows,
                )

    async def pair_checkpoints(self) -> dict[int, int]:
        async with self.transaction() as db:
            return dict(
                (
                    await db.execute(
                        select(
                            market_pair_status.c.instrument_id,
                            market_pair_status.c.last_trade_id,
                        ).where(market_pair_status.c.last_trade_id.is_not(None))
                    )
                )
                .tuples()
                .all()
            )

    async def candle_checkpoints(self) -> dict[int, dict[str, int]]:
        checkpoints: dict[int, dict[str, int]] = {}
        async with self.transaction() as db:
            for row in await db.execute(select(market_candle_progress)):
                checkpoints.setdefault(row.instrument_id, {})[row.interval] = epoch_ms(
                    row.through_opened_at
                )
        return checkpoints

    async def save_candle_progress(
        self, instrument_id: int, interval: str, opened_ms: int
    ) -> None:
        statement = insert(market_candle_progress).values(
            instrument_id=instrument_id,
            interval=interval,
            through_opened_at=utc_from_ms(opened_ms),
        )
        async with self.transaction() as db:
            await db.execute(
                statement.on_conflict_do_update(
                    index_elements=list(market_candle_progress.primary_key.columns),
                    set_={"through_opened_at": statement.excluded.through_opened_at},
                    where=market_candle_progress.c.through_opened_at
                    < statement.excluded.through_opened_at,
                )
            )

    async def save_trade_observations(
        self, instrument_id: int, trades: dict[datetime, Trade]
    ) -> None:
        async with self.transaction() as db:
            await upsert_trades(db, {instrument_id: trades})

    async def save_status(
        self,
        connection: ConnectionState,
        now: datetime,
        pairs: list[dict],
        observations: list[dict],
        trades: dict[int, dict[datetime, Trade]] | None = None,
        *,
        evaluate: Callable[[AsyncConnection], Awaitable[None]] | None = None,
    ) -> bool:
        async with self.transaction(repeatable_read=evaluate is not None) as db:
            status = insert(market_worker_status).values(
                id=1,
                connection=connection,
                updated_at=now,
                snapshot_id=1,
            )
            accepted = await db.scalar(
                status.on_conflict_do_update(
                    index_elements=[market_worker_status.c.id],
                    set_={
                        "connection": status.excluded.connection,
                        "updated_at": now,
                        "snapshot_id": func.coalesce(
                            market_worker_status.c.snapshot_id, 0
                        )
                        + 1,
                    },
                    where=(
                        market_worker_status.c.updated_at <= status.excluded.updated_at
                        if evaluate is not None
                        else None
                    ),
                ).returning(market_worker_status.c.id)
            )
            if accepted is None:
                return False
            if pairs:
                pair_status = insert(market_pair_status)
                await db.execute(
                    pair_status.on_conflict_do_update(
                        index_elements=[market_pair_status.c.instrument_id],
                        set_={
                            "utc_date": pair_status.excluded.utc_date,
                            "observed_at": func.coalesce(
                                pair_status.excluded.observed_at,
                                market_pair_status.c.observed_at,
                            ),
                            "last_trade_id": pair_status.excluded.last_trade_id,
                            "reason": pair_status.excluded.reason,
                            "risk_evidence": pair_status.excluded.risk_evidence,
                        },
                    ),
                    pairs,
                )
            if observations:
                await db.execute(
                    upsert_rows(market_observations, observations), observations
                )
            if trades:
                await upsert_trades(db, trades)
            if evaluate is not None:
                try:
                    async with db.begin_nested():
                        await evaluate(db)
                except ScannerPublicationExpired:
                    pass
                except (SQLAlchemyError, OSError, ArithmeticError, ValueError) as error:
                    # A usable connection can still commit public ingestion after
                    # the scanner savepoint rolls back.
                    if db.closed or db.invalidated or not db.in_transaction():
                        raise
                    if isinstance(error, DBAPIError):
                        if error.connection_invalidated:
                            raise
                        if getattr(error.orig, "sqlstate", None) == "40001":
                            return True
                    structlog.get_logger(__name__).warning(
                        "scanner_publication_failed", error_type=type(error).__name__
                    )
        return True


async def upsert_trades(
    db: AsyncConnection, trades: dict[int, dict[datetime, Trade]]
) -> None:
    rows = [
        {
            "instrument_id": instrument_id,
            "observed_minute": minute,
            "trade_id": trade.trade_id,
            "trade_price": trade.price,
            "trade_quantity": trade.quantity,
        }
        for instrument_id, buckets in trades.items()
        for minute, trade in buckets.items()
    ]
    if rows:
        statement = insert(market_observations)
        await db.execute(
            statement.on_conflict_do_update(
                index_elements=list(market_observations.primary_key.columns),
                set_={
                    key: statement.excluded[key]
                    for key in ("trade_id", "trade_price", "trade_quantity")
                },
                where=market_observations.c.trade_id.is_(None)
                | (market_observations.c.trade_id < statement.excluded.trade_id),
            ),
            rows,
        )


def upsert_rows(table, rows: list[dict]):
    statement = insert(table)
    return statement.on_conflict_do_update(
        index_elements=list(table.primary_key.columns),
        set_={
            key: statement.excluded[key]
            for key in rows[0]
            if key not in table.primary_key.columns
        },
    )


async def scanner_status(
    engine: AsyncEngine, now: datetime, favorites: frozenset[str]
) -> ScannerStatus:
    async with engine.connect() as db:
        # Read the publication and its corresponding status in the same snapshot.
        connection = await db.execution_options(isolation_level="REPEATABLE READ")
        async with connection.begin():
            worker = (await connection.execute(select(market_worker_status))).first()
            universe = (
                await connection.execute(
                    select(market_universes)
                    .order_by(market_universes.c.utc_date.desc())
                    .limit(1)
                )
            ).first()
            status_by_symbol = {}
            if universe is not None:
                statuses = await connection.execute(
                    select(market_instruments.c.symbol, market_pair_status)
                    .join(
                        market_pair_status,
                        market_pair_status.c.instrument_id == market_instruments.c.id,
                    )
                    .where(market_pair_status.c.utc_date == universe.utc_date)
                )
                status_by_symbol = {row.symbol: row for row in statuses}

    state: ConnectionState = "starting"
    if worker is not None:
        state = (
            "stale"
            if now - worker.updated_at >= WORKER_STALE_AFTER
            else worker.connection
        )
    pairs = []
    for pair in universe.pairs if universe is not None else []:
        current = status_by_symbol.get(pair["symbol"])
        observed = current.observed_at if current is not None else None
        reason = current.reason if current is not None else "Waiting for market data"
        if state != "connected":
            reason = "Market data worker is not connected"
        elif reason is None and (
            observed is None or now - observed >= PAIR_STALE_AFTER
        ):
            reason = "Live market data is stale"
        pairs.append(
            PairStatus(
                **pair,
                favorite=pair["base_asset"] in favorites,
                available=reason is None,
                reason=reason,
                observed_at=observed,
            )
        )
    return ScannerStatus(
        connection=state,
        published_at=universe.published_at if universe is not None else None,
        updated_at=worker.updated_at if worker is not None else None,
        refresh_due=universe is None or universe.utc_date < now.date(),
        pairs=pairs,
    )
