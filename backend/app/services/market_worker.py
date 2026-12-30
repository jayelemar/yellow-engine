import asyncio
from collections import deque
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from functools import partial
from typing import NoReturn

import structlog
from app.core.market_constants import MarketSettings
from app.services.binance_market import BinanceMarketClient, MarketDataError
from app.services.market_ingestion import (
    METADATA_STALE_AFTER,
    LivePair,
    MarketFeed,
    execution_snapshot,
)
from app.services.market_rules import Instrument
from app.services.market_selection import discover_universe
from app.services.market_store import (
    PAIR_STALE_AFTER,
    MarketWriter,
    PublishedPair,
    market_writer,
)
from app.services.opportunity_store import OpportunityPublisher
from app.services.paper_account import exposed_instruments
from app.services.paper_execution import BidObservation
from app.services.paper_store import paper_cycle
from app.services.risk_market import PairEvidence
from app.services.strategy_analysis import Quote
from app.services.trading import Environment, set_trading_environment
from app.services.trading_modes import reset_operation_mode
from asyncpg import PostgresError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine


def utc_now() -> datetime:
    return datetime.now(UTC)


class MarketWorker:
    def __init__(
        self, client: BinanceMarketClient, settings: MarketSettings, clock=utc_now
    ):
        self.client = client
        self.settings = settings
        self.clock = clock
        self.lineup_day: date | None = None
        self.lineup: list[PublishedPair] = []
        self.lineup_changed = asyncio.Event()
        self.feed: MarketFeed | None = None
        self.last_connected = False
        self.opportunities = OpportunityPublisher(settings, clock)
        self.execution_started = False
        self.reconciled_feed: MarketFeed | None = None
        self.protective_bids: dict[str, tuple[int, deque[BidObservation]]] = {}

    async def run(self, engine: AsyncEngine) -> NoReturn:
        logger = structlog.get_logger(__name__)
        while True:
            try:
                async with market_writer(engine) as storage:
                    if storage is not None:
                        await self.run_writer(storage)
            except* (SQLAlchemyError, PostgresError, OSError, ValueError):
                logger.warning("market_worker_retry")
            await asyncio.sleep(5)

    async def run_writer(self, storage: MarketWriter) -> None:
        if not self.execution_started:
            async with storage.transaction() as db:
                await reset_operation_mode(db)
            self.execution_started = True
        self.lineup_day, self.lineup = await storage.latest_universe()
        self.feed = None
        self.last_connected = self.lineup_day is not None
        await storage.save_status("starting", self.clock(), [], [])
        try:
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(self.refresh(storage))
                tasks.create_task(self.ingest(storage))
                tasks.create_task(self.persist_status(storage))
        finally:
            try:
                await storage.save_status("reconnecting", self.clock(), [], [])
            except (SQLAlchemyError, PostgresError, OSError):
                structlog.get_logger(__name__).warning(
                    "market_worker_stop_status_unavailable"
                )

    async def refresh(self, storage: MarketWriter) -> NoReturn:
        logger = structlog.get_logger(__name__)
        delay = 5
        while True:
            now = self.clock()
            if self.lineup_day is not None and self.lineup_day >= now.date():
                await asyncio.sleep(5)
                continue
            try:
                pairs, evidence = await discover_universe(
                    self.client,
                    storage,
                    now,
                    self.settings,
                )
                if self.clock().date() == now.date():
                    if await storage.publish(now.date(), pairs, evidence):
                        self.lineup_day, self.lineup = now.date(), pairs
                        logger.info("market_universe_published", pairs=len(pairs))
                    else:
                        self.lineup_day, self.lineup = await storage.latest_universe()
                    self.feed = None
                    self.lineup_changed.set()
                    delay = 5
            except* (MarketDataError, ArithmeticError, KeyError, TypeError, ValueError):
                logger.warning("market_universe_retry", retry_seconds=delay)
            if self.lineup_day != now.date():
                await asyncio.sleep(delay)
                delay = min(120, delay * 2)

    async def ingest(self, storage: MarketWriter) -> NoReturn:
        logger = structlog.get_logger(__name__)
        delay = 1
        while True:
            self.lineup_changed.clear()
            if self.lineup_day is None:
                await self.lineup_changed.wait()
                continue
            catalog = [
                Instrument(pair.symbol, pair.base_asset, "USDT", True)
                for pair in self.lineup
            ]
            extras = await self.paper_instruments(storage)
            listed = {row.symbol for row in catalog}
            catalog.extend(
                Instrument(symbol, base, "USDT", True)
                for symbol, base in extras
                if symbol not in listed
            )
            ids = await storage.instruments(catalog)
            checkpoints = await storage.pair_checkpoints()
            candle_checkpoints = await storage.candle_checkpoints()
            if self.lineup_changed.is_set():
                continue
            self.protective_bids = {
                row.symbol: self.protective_bids.get(
                    row.symbol, (ids[row.symbol], deque(maxlen=512))
                )
                for row in catalog
            }
            live_pairs = {
                row.symbol: LivePair(
                    ids[row.symbol],
                    row,
                    checkpoints.get(ids[row.symbol]),
                    closed_through=candle_checkpoints.get(ids[row.symbol], {}),
                    executable_bids=self.protective_bids[row.symbol][1],
                )
                for row in catalog
            }
            feed = MarketFeed(
                self.client, storage, self.settings, self.clock, live_pairs
            )
            self.feed = feed
            started = self.clock()
            try:
                await self.follow_feed(feed)
            except* (MarketDataError, ArithmeticError, KeyError, TypeError, ValueError):
                logger.warning("market_stream_retry", retry_seconds=delay)
            self.feed = None
            self.last_connected = True
            if self.lineup_changed.is_set():
                delay = 1
                continue
            if self.clock() - started >= timedelta(minutes=1):
                delay = 1
            try:
                await asyncio.wait_for(self.lineup_changed.wait(), timeout=delay)
            except TimeoutError:
                delay = min(60, delay * 2)

    async def follow_feed(self, feed: MarketFeed) -> None:
        streaming = asyncio.create_task(feed.run())
        changed = asyncio.create_task(self.lineup_changed.wait())
        try:
            done, _ = await asyncio.wait(
                (streaming, changed), return_when=asyncio.FIRST_COMPLETED
            )
            if streaming in done:
                streaming.result()
        finally:
            for task in (streaming, changed):
                if not task.done():
                    task.cancel()
            await asyncio.gather(streaming, changed, return_exceptions=True)

    async def paper_instruments(self, storage: MarketWriter) -> list[tuple[str, str]]:
        async with storage.transaction() as db:
            # Keep public quotes for dormant Paper residuals across mode changes.
            await set_trading_environment(db, Environment.PAPER)
            return await exposed_instruments(db)

    async def persist_status(self, storage: MarketWriter) -> NoReturn:
        while True:
            await self.persist_snapshot(storage)
            await asyncio.sleep(2)

    async def persist_snapshot(self, storage: MarketWriter) -> None:
        now = self.clock()
        feed = self.feed

        def feed_current() -> bool:
            return feed is not None and self.feed is feed and feed.connected

        lineup_day = self.lineup_day
        connection = "reconnecting" if self.last_connected else "starting"
        pairs, observations, sampled = [], [], []
        trades, quotes, risk_pairs = {}, {}, {}
        bid_history = {
            identifier: tuple(events)
            for identifier, events in self.protective_bids.values()
            if events
        }
        listed = {pair.symbol for pair in self.lineup}
        minute = now.replace(second=0, microsecond=0)
        if feed is not None and feed.connected:
            connection = "connected"
            daily_expiry = datetime.combine(now.date() + timedelta(days=1), time(), UTC)
            for pair in feed.pairs.values():
                reason, observed = pair.availability(now, self.settings)
                book = (
                    pair.book.measure(self.settings) if pair.book is not None else None
                )
                rules = pair.risk_rules
                if rules is not None and pair.risk_reference is not None:
                    reference = pair.risk_reference
                    if (
                        reference.exchange_price is None
                        and pair.latest_trade is not None
                    ):
                        reference = reference.model_copy(
                            update={
                                "last_price": pair.latest_trade.price,
                                "last_at": pair.latest_trade.occurred_at,
                            }
                        )
                    rules = rules.model_copy(update={"reference": reference})
                execution_book = (
                    execution_snapshot(pair.book, pair.book_at, self.settings, book)
                    if pair.book is not None and pair.book_at is not None
                    else None
                )
                risk_pair = PairEvidence(
                    book_at=pair.book_at,
                    bid=book.bid if book else None,
                    ask=book.ask if book else None,
                    rules=rules,
                    below_depth_floor=book.below_depth_floor if book else None,
                    execution_book=execution_book,
                )
                risk_pairs[pair.instrument_id] = risk_pair
                if pair.executable_bids:
                    bid_history[pair.instrument_id] = tuple(pair.executable_bids)
                if not listed or pair.instrument.symbol in listed:
                    pairs.append(
                        {
                            "instrument_id": pair.instrument_id,
                            "utc_date": lineup_day,
                            "observed_at": observed,
                            "last_trade_id": pair.checkpoint,
                            "reason": reason,
                            "risk_evidence": risk_pair.model_dump(mode="json"),
                        }
                    )
                if pair.dirty_trades:
                    trades[pair.instrument_id] = pair.dirty_trades.copy()
                observation = pair.observation(minute, self.settings)
                expires = None
                if observed is not None and pair.metadata_at is not None:
                    expires = min(
                        observed + PAIR_STALE_AFTER,
                        pair.metadata_at + METADATA_STALE_AFTER,
                        daily_expiry,
                    )
                quotes[pair.instrument_id] = Quote(
                    price=pair.ticker_price,
                    ticker_at=pair.ticker_at,
                    book_at=pair.book_at,
                    spread_bps=observation["spread_bps"],
                    bid_depth=observation["bid_depth"],
                    ask_depth=observation["ask_depth"],
                    expires_at=expires,
                    reason=reason,
                )
                if (
                    observed is not None
                    and now - observed < PAIR_STALE_AFTER
                    and pair.last_observation != minute
                ):
                    observations.append(observation)
                    sampled.append(pair)
        accepted = await storage.save_status(
            connection,
            now,
            pairs,
            observations,
            trades,
            evaluate=partial(
                self.opportunities.publish,
                lineup_day=lineup_day,
                captured_at=now,
                quotes=quotes,
                risk_pairs=risk_pairs,
            ),
            still_connected=feed_current,
        )
        if accepted is False:
            return
        if feed is not None:
            for pair in feed.pairs.values():
                for bucket, trade in trades.get(pair.instrument_id, {}).items():
                    if pair.dirty_trades.get(bucket) == trade:
                        pair.dirty_trades.pop(bucket)
        for pair in sampled:
            pair.last_observation = minute
        detached = connection == "connected" and not feed_current()
        if detached:
            await storage.disconnect_status()
        await self.execute_paper(
            storage, risk_pairs, bid_history, now, feed, feed_current
        )
        if connection == "connected" and not detached and not feed_current():
            await storage.disconnect_status()

    async def execute_paper(
        self,
        storage: MarketWriter,
        risk_pairs: dict[int, PairEvidence],
        bid_history: dict[int, tuple[BidObservation, ...]],
        captured_at: datetime,
        feed: MarketFeed | None,
        feed_current: Callable[[], bool],
    ) -> None:
        try:
            connected = feed if feed_current() else None
            async with storage.transaction() as db:
                reconciled = await paper_cycle(
                    db,
                    self.clock,
                    self.settings,
                    risk_pairs,
                    self.opportunities.windows,
                    bid_history,
                    captured_at=captured_at,
                    recover=connected is not None
                    and connected is not self.reconciled_feed,
                    feed_current=feed_current,
                )
            self.reconciled_feed = connected if reconciled else None
        except (SQLAlchemyError, PostgresError, OSError, ValueError) as error:
            structlog.get_logger(__name__).warning(
                "paper_execution_retry", error_type=type(error).__name__
            )
