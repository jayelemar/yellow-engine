import asyncio
from collections import deque
from collections.abc import Callable, Mapping
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal

import structlog
from app.core.market_constants import MarketSettings
from app.services.binance_market import BinanceMarketClient, MarketDataError
from app.services.market_rules import (
    DAY_MS,
    INTERVAL_MS,
    VOLUME_DAYS,
    Book,
    BookGap,
    BookMeasures,
    Candle,
    Instrument,
    average_daily_quote_volume,
    instrument_reason,
    listing_is_proven,
    parse_candles,
    parse_instruments,
)
from app.services.market_selection import closed_history, listing_evidence
from app.services.market_store import (
    PAIR_STALE_AFTER,
    MarketWriter,
    epoch_ms,
    utc_from_ms,
)
from app.services.paper_execution import BidObservation, BookSnapshot
from app.services.risk_filters import (
    EntryIntent,
    Reference,
    SpotRules,
    parse_spot_rules,
)


def execution_snapshot(
    book: Book,
    at: datetime,
    settings: MarketSettings,
    measures: BookMeasures | None = None,
) -> BookSnapshot | None:
    measured = measures or book.measure(settings)
    if book.executable_bid() is None and measured.bid_depth != 0:
        return None
    bids, asks = book.executable_levels(20)
    return BookSnapshot(
        sequence=book.last_update_id,
        observed_at=at,
        bids=bids,
        asks=asks,
        bid_depth=measured.bid_depth
        if (
            measured.bid_window_complete
            or (
                measured.bid_depth is not None
                and measured.bid_depth >= settings.min_depth
            )
        )
        else None,
        ask_depth=measured.ask_depth
        if (
            measured.ask_window_complete
            or (
                measured.ask_depth is not None
                and measured.ask_depth >= settings.min_depth
            )
        )
        else None,
        spread_bps=measured.spread_bps,
    )


LIVE_INTERVALS = ("1m", "5m", "15m", "1h", "4h")
BAR_GRACE_MS = 5_000
INITIAL_BARS = 100
BOOK_LIMIT = 1000
WIDE_BOOK_LIMIT = 5000
BOOK_RESNAPSHOT_PERIOD = timedelta(seconds=60)
BOOK_BUFFER = 2048
METADATA_PERIOD = 60
METADATA_STALE_AFTER = timedelta(seconds=120)
TRADE_BACKFILL_LIMIT = 1000
TRADE_BUCKET_LIMIT = 120
DAILY_HISTORY_INCOMPLETE = "30-day candle history is incomplete"

REASONS = {
    "market_inactive": "Market is not trading on Binance Spot",
    "quote_not_usdt": "Market is no longer quoted in USDT",
    "stablecoin_base": "Base asset is excluded by scanner settings",
    "book_missing": "Waiting for a valid order book",
    "book_crossed": "Order book has invalid bid and ask prices",
    "book_depth_incomplete": "Order book depth is incomplete",
    "book_gap": "Order book updates are incomplete",
    "spread_too_wide": "Bid–ask spread exceeds the configured maximum",
    "depth_too_low": "Order book depth is below the configured minimum",
}


@dataclass(frozen=True)
class Trade:
    trade_id: int
    occurred_at: datetime
    price: Decimal
    quantity: Decimal

    @classmethod
    def parse(cls, payload: dict) -> "Trade":
        trade = cls(
            trade_id=int(payload["a"]),
            occurred_at=utc_from_ms(int(payload["T"])),
            price=Decimal(payload["p"]),
            quantity=Decimal(payload["q"]),
        )
        if trade.trade_id < 0 or not (
            trade.price.is_finite()
            and trade.price > 0
            and trade.quantity.is_finite()
            and trade.quantity > 0
        ):
            raise ValueError("Invalid aggregate trade")
        return trade


@dataclass
class LivePair:
    instrument_id: int
    instrument: Instrument
    checkpoint: int | None
    book: Book | None = None
    book_at: datetime | None = None
    depth_events: deque[dict] = field(default_factory=lambda: deque(maxlen=BOOK_BUFFER))
    depth_overflows: int = 0
    book_limit: int = BOOK_LIMIT
    last_snapshot_at: datetime | None = None
    ticker_price: Decimal | None = None
    ticker_at: datetime | None = None
    metadata_at: datetime | None = None
    metadata_reason: str | None = None
    risk_rules: SpotRules | None = None
    risk_reference: Reference | None = None
    risk_history_through: int | None = None
    daily_checked: date | None = None
    daily_reason: str | None = None
    pending_bars: dict[str, dict[int, Candle]] = field(default_factory=dict)
    closed_through: dict[str, int] = field(default_factory=dict)
    latest_trade: Trade | None = None
    pending_trade: Trade | None = None
    dirty_trades: dict[datetime, Trade] = field(default_factory=dict)
    last_observation: datetime | None = None
    executable_bids: deque[BidObservation] = field(
        default_factory=lambda: deque(maxlen=512)
    )

    def observe_executable_bid(self, settings: MarketSettings) -> None:
        if self.book is None or self.book_at is None:
            return
        snapshot = execution_snapshot(self.book, self.book_at, settings)
        if snapshot is not None and snapshot.bid is not None:
            self.executable_bids.append(
                BidObservation(
                    sequence=snapshot.sequence,
                    at=self.book_at,
                    bid=snapshot.bid,
                    book=snapshot,
                )
            )

    def accept_trade(self, trade: Trade, *, record_observation: bool = True) -> None:
        if self.checkpoint is not None:
            if trade.trade_id <= self.checkpoint:
                return
            if trade.trade_id != self.checkpoint + 1:
                if (
                    self.pending_trade is None
                    or trade.trade_id > self.pending_trade.trade_id
                ):
                    self.pending_trade = trade
                return
        if record_observation:
            bucket = trade.occurred_at.replace(second=0, microsecond=0)
            if (
                len(self.dirty_trades) >= TRADE_BUCKET_LIMIT
                and bucket not in self.dirty_trades
            ):
                raise MarketDataError("Aggregate trade observation buffer is full")
            self.dirty_trades[bucket] = trade
        self.checkpoint = trade.trade_id
        self.latest_trade = trade
        if (
            self.pending_trade is not None
            and self.checkpoint >= self.pending_trade.trade_id
        ):
            self.pending_trade = None

    def accept_depth(
        self, payload: dict, event_time: datetime, settings: MarketSettings
    ) -> None:
        if self.book is not None:
            try:
                if self.book.apply(payload):
                    self.book_at = max(self.book_at or event_time, event_time)
                    self.observe_executable_bid(settings)
                return
            except BookGap:
                self.book = None
                self.book_at = None
        if len(self.depth_events) == BOOK_BUFFER:
            self.depth_overflows += 1
        self.depth_events.append(payload)

    def accept_bar(self, payload: dict) -> None:
        interval = payload["i"]
        if interval not in LIVE_INTERVALS or payload["x"] is not True:
            return
        candle = parse_candles(
            [
                [
                    *(payload[key] for key in ("t", "o", "h", "l", "c", "v", "T", "q")),
                    None,
                    None,
                    payload.get("Q"),
                ]
            ],
            interval=interval,
        )[0]
        pending = self.pending_bars.setdefault(interval, {})
        pending[candle.open_ms] = candle
        if len(pending) > INITIAL_BARS:
            del pending[min(pending)]

    def availability(
        self, now: datetime, settings: MarketSettings
    ) -> tuple[str | None, datetime | None]:
        observed = (
            min(self.book_at, self.ticker_at)
            if self.book_at is not None and self.ticker_at is not None
            else None
        )
        if self.metadata_at is None or now - self.metadata_at >= METADATA_STALE_AFTER:
            return "Current Binance market status is unavailable", observed
        if self.metadata_reason is not None:
            return self.metadata_reason, observed
        if self.book is None or self.book_at is None:
            return "Order book is resynchronizing", None
        if self.ticker_at is None:
            return "Waiting for a current ticker", None
        assert observed is not None
        if now - observed >= PAIR_STALE_AFTER:
            return "Live market data is stale", observed
        reason = self.book.measure(settings).reason
        if reason is not None:
            return REASONS[reason], observed
        if self.pending_trade is not None:
            return "Aggregate trade history is incomplete", observed
        now_ms = epoch_ms(now) - BAR_GRACE_MS
        for interval in LIVE_INTERVALS:
            step = INTERVAL_MS[interval]
            expected = now_ms // step * step - step
            if self.closed_through.get(interval, 0) < expected:
                return f"{interval} candle history is incomplete", observed
        if self.daily_checked != now.date():
            return "Waiting for current daily eligibility data", observed
        if self.daily_reason is not None:
            return self.daily_reason, observed
        return None, observed

    def observation(self, minute: datetime, settings: MarketSettings) -> dict:
        measures = self.book.measure(settings) if self.book is not None else None
        return {
            "instrument_id": self.instrument_id,
            "observed_minute": minute,
            "ticker_price": self.ticker_price,
            "spread_bps": measures.spread_bps if measures is not None else None,
            "bid_depth": measures.bid_depth if measures is not None else None,
            "ask_depth": measures.ask_depth if measures is not None else None,
        }


class MarketFeed:
    def __init__(
        self,
        client: BinanceMarketClient,
        storage: MarketWriter,
        settings: MarketSettings,
        clock: Callable[[], datetime],
        pairs: dict[str, LivePair],
    ) -> None:
        self.client = client
        self.storage = storage
        self.settings = settings
        self.clock = clock
        self.pairs = pairs
        self.connected = False

    async def run(self) -> None:
        if not self.pairs:
            self.connected = True
            await asyncio.Event().wait()
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(self.receive())
            tasks.create_task(self.update_metadata())
            tasks.create_task(self.recover())
            tasks.create_task(self.update_risk_evidence())

    async def receive(self) -> None:
        try:
            async with aclosing(self.client.stream(tuple(self.pairs))) as events:
                async for payload in events:
                    try:
                        self.accept_event(payload)
                    except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
                        raise MarketDataError(
                            "Invalid public market stream event"
                        ) from exc
                    self.connected = True
            raise MarketDataError("Market data connection ended")
        finally:
            self.connected = False

    def accept_event(self, payload: dict) -> None:
        pair = self.pairs.get(payload.get("s"))
        if pair is None:
            return
        event = payload["e"]
        if event == "referencePrice":
            self.accept_risk_reference(pair, payload)
            return
        occurred = utc_from_ms(int(payload["E"]))
        if occurred > self.clock() + timedelta(seconds=5):
            raise ValueError("Market event has a future timestamp")
        if event == "depthUpdate":
            pair.accept_depth(payload, occurred, self.settings)
        elif event == "24hrTicker":
            price = Decimal(payload["c"])
            if not price.is_finite() or price <= 0:
                raise ValueError("Invalid market ticker")
            if pair.ticker_at is None or occurred >= pair.ticker_at:
                pair.ticker_at = occurred
                pair.ticker_price = price
        elif event == "aggTrade":
            pair.accept_trade(Trade.parse(payload))
        elif event == "kline":
            pair.accept_bar(payload["k"])

    async def update_metadata(self) -> None:
        logger = structlog.get_logger(__name__)
        while True:
            try:
                metadata = await self.client.exchange_info()
                instruments = {row.symbol: row for row in parse_instruments(metadata)}
                raw_symbols = {row["symbol"]: row for row in metadata["symbols"]}
                observed = self.clock()
                for symbol, pair in self.pairs.items():
                    current = instruments.get(symbol)
                    pair.metadata_at = observed
                    pair.risk_rules = None
                    if (
                        current is None
                        or current.base_asset != pair.instrument.base_asset
                    ):
                        pair.metadata_reason = (
                            "Market is no longer available on Binance Spot"
                        )
                    else:
                        reason = instrument_reason(current, self.settings)
                        pair.metadata_reason = (
                            REASONS[reason] if reason is not None else None
                        )
                        try:
                            pair.risk_rules = parse_spot_rules(
                                raw_symbols[symbol],
                                metadata["exchangeFilters"],
                                observed,
                            )
                        except (ArithmeticError, KeyError, TypeError, ValueError):
                            # Keep Phase 4 availability independent of filter parsing.
                            pass
            except (MarketDataError, ValueError):
                logger.warning("market_symbol_status_retry")
            await asyncio.sleep(METADATA_PERIOD)

    async def update_risk_evidence(self) -> None:
        logger = structlog.get_logger(__name__)
        parallelism = asyncio.Semaphore(4)

        async def update(pair: LivePair) -> None:
            async with parallelism:
                try:
                    await self.repair_risk_history(pair)
                except (
                    MarketDataError,
                    ArithmeticError,
                    KeyError,
                    TypeError,
                    ValueError,
                ):
                    logger.warning(
                        "risk_history_unavailable", symbol=pair.instrument.symbol
                    )
                if pair.risk_rules is None:
                    pair.risk_reference = None
                    return
                try:
                    await self.read_risk_reference(pair, pair.risk_rules)
                except (
                    MarketDataError,
                    ArithmeticError,
                    KeyError,
                    TypeError,
                    ValueError,
                ):
                    logger.warning(
                        "risk_reference_unavailable", symbol=pair.instrument.symbol
                    )

        while True:
            async with asyncio.TaskGroup() as batch:
                for pair in self.pairs.values():
                    batch.create_task(update(pair))
            await asyncio.sleep(10)

    async def repair_risk_history(self, pair: LivePair) -> None:
        step = INTERVAL_MS["1h"]
        cutoff = epoch_ms(self.clock()) // step * step
        if (
            pair.risk_history_through == cutoff
            or pair.closed_through.get("1h", 0) < cutoff - step
        ):
            return
        candles = await closed_history(
            self.client,
            self.storage,
            pair.instrument.symbol,
            pair.instrument_id,
            "1h",
            cutoff - 25 * step,
            cutoff,
            step,
            require_taker_buy_quote=True,
        )
        if len(candles) == 25 and all(
            candle.taker_buy_quote is not None for candle in candles
        ):
            pair.risk_history_through = cutoff

    def accept_risk_reference(self, pair: LivePair, payload: dict) -> None:
        prior = pair.risk_reference
        try:
            if type(payload["t"]) is not int or payload["t"] < 0:
                raise ValueError("Invalid reference timestamp")
            observed_at = utc_from_ms(payload["t"])
            received_at = self.clock()
            if observed_at > received_at:
                return
            raw_price = payload["r"]
            if raw_price is not None and not isinstance(raw_price, str):
                raise ValueError("Invalid reference price")
            price = Decimal(raw_price) if raw_price is not None else None
            if price is not None and (not price.is_finite() or price <= 0):
                raise ValueError("Invalid reference price")
            if (
                prior is not None
                and prior.exchange_at is not None
                and payload["t"]
                and observed_at < prior.exchange_at
            ):
                return
            reference = Reference(
                checked_at=received_at,
                exchange_price=price,
                exchange_at=observed_at if payload["t"] else None,
            )
            if prior is not None and prior.exchange_price is None and price is None:
                reference = reference.model_copy(
                    update={
                        "average_price": prior.average_price,
                        "average_at": prior.average_at,
                        "average_minutes": prior.average_minutes,
                    }
                )
            pair.risk_reference = reference
        except (ArithmeticError, KeyError, TypeError, ValueError):
            pair.risk_reference = None

    async def read_risk_reference(self, pair: LivePair, rules: SpotRules) -> None:
        windows = set(rules.reference_windows(EntryIntent.PRICED_BUY))
        windows.update(rules.reference_windows(EntryIntent.MARKET_BUY))
        if (
            not (windows - {0})
            or pair.risk_reference is None
            or pair.risk_reference.exchange_price is not None
        ):
            return
        average = await self.client.average_price(pair.instrument.symbol)
        current = pair.risk_reference
        if (
            pair.risk_rules is rules
            and current is not None
            and current.exchange_price is None
        ):
            pair.risk_reference = Reference(
                checked_at=current.checked_at,
                exchange_at=current.exchange_at,
                average_price=average["price"],
                average_at=utc_from_ms(average["closeTime"]),
                average_minutes=average["mins"],
            )

    async def recover(self) -> None:
        logger = structlog.get_logger(__name__)
        parallelism = asyncio.Semaphore(4)

        async def repair(pair: LivePair) -> None:
            async with parallelism:
                for step in (
                    self.repair_book,
                    self.repair_trades,
                    self.repair_bars,
                    self.repair_daily,
                ):
                    try:
                        await step(pair)
                    except (MarketDataError, ValueError):
                        logger.warning(
                            "market_history_retry", symbol=pair.instrument.symbol
                        )

        while True:
            async with asyncio.TaskGroup() as batch:
                for pair in self.pairs.values():
                    batch.create_task(repair(pair))
            await asyncio.sleep(2)

    async def repair_book(self, pair: LivePair) -> None:
        now = self.clock()
        if pair.book is not None:
            incomplete = (
                pair.book.measure(self.settings).reason == "book_depth_incomplete"
            )
            due = (
                pair.last_snapshot_at is not None
                and now - pair.last_snapshot_at >= BOOK_RESNAPSHOT_PERIOD
            )
            if not incomplete or (pair.book_limit == WIDE_BOOK_LIMIT and not due):
                return
            pair.book_limit = WIDE_BOOK_LIMIT
            pair.book = None
            pair.book_at = None
        if not pair.depth_events:
            return
        overflows = pair.depth_overflows
        raw = await self.client.depth(pair.instrument.symbol, limit=pair.book_limit)
        if pair.depth_overflows != overflows:
            return
        recovered_bids: list[BidObservation] = []

        def remember(book: Book, event: Mapping[str, object]) -> None:
            timestamp = event["E"]
            if isinstance(timestamp, int):
                at = utc_from_ms(timestamp)
                if recovered_bids:
                    at = max(at, recovered_bids[-1].at)
                snapshot = execution_snapshot(book, at, self.settings)
                if snapshot is not None and snapshot.bid is not None:
                    recovered_bids.append(
                        BidObservation(
                            sequence=snapshot.sequence,
                            at=at,
                            bid=snapshot.bid,
                            book=snapshot,
                        )
                    )

        try:
            pair.book = Book.from_buffered_snapshot(
                raw, pair.depth_events, depth_limit=pair.book_limit, on_update=remember
            )
        except BookGap:
            return
        if pair.book.last_update_id > raw["lastUpdateId"]:
            last = next(
                event
                for event in pair.depth_events
                if int(event["u"]) == pair.book.last_update_id
            )
            pair.book_at = utc_from_ms(int(last["E"]))
            pair.executable_bids.extend(recovered_bids)
        pair.last_snapshot_at = now
        pair.depth_events.clear()

    async def repair_trades(self, pair: LivePair) -> None:
        if pair.pending_trade is None or pair.checkpoint is None:
            return
        target = pair.pending_trade
        after = pair.checkpoint + 1
        raw = await self.client.aggregate_trades(
            pair.instrument.symbol,
            after,
            limit=min(TRADE_BACKFILL_LIMIT, target.trade_id - after + 1),
        )
        recovered = []
        expected = pair.checkpoint + 1
        for payload in raw:
            trade = Trade.parse(payload)
            if trade.trade_id < expected:
                continue
            if trade.trade_id != expected:
                break
            recovered.append(trade)
            expected += 1
        if recovered:
            await self.storage.save_trade_observations(
                pair.instrument_id,
                {
                    trade.occurred_at.replace(second=0, microsecond=0): trade
                    for trade in recovered
                },
            )
            for trade in recovered:
                pair.accept_trade(trade, record_observation=False)
        target = pair.pending_trade
        if target is not None and target.trade_id == pair.checkpoint + 1:
            pair.accept_trade(target)

    async def repair_bars(self, pair: LivePair) -> None:
        for interval in LIVE_INTERVALS:
            step = INTERVAL_MS[interval]
            cutoff = epoch_ms(self.clock()) // step * step
            pending = pair.pending_bars.setdefault(interval, {})
            buffered = [
                candle for candle in pending.values() if candle.open_ms < cutoff
            ]
            if buffered:
                await self.storage.save_candles(pair.instrument_id, interval, buffered)
                for candle in buffered:
                    pending.pop(candle.open_ms, None)
            previous = pair.closed_through.get(interval)
            start = (
                cutoff - INITIAL_BARS * step if previous is None else previous + step
            )
            if start >= cutoff:
                continue
            page_end = min(cutoff, start + INITIAL_BARS * step)
            rows = await closed_history(
                self.client,
                self.storage,
                pair.instrument.symbol,
                pair.instrument_id,
                interval,
                start,
                page_end,
                step,
            )
            if previous is None and len(rows) != INITIAL_BARS:
                continue
            next_expected = start
            for row in rows:
                if row.open_ms != next_expected:
                    break
                next_expected += step
            if next_expected > start:
                through = next_expected - step
                await self.storage.save_candle_progress(
                    pair.instrument_id, interval, through
                )
                pair.closed_through[interval] = through

    async def repair_daily(self, pair: LivePair) -> None:
        now = self.clock()
        if (
            pair.daily_checked == now.date()
            and pair.daily_reason != DAILY_HISTORY_INCOMPLETE
        ):
            return
        cutoff = epoch_ms(now) // DAY_MS * DAY_MS
        candles = await closed_history(
            self.client,
            self.storage,
            pair.instrument.symbol,
            pair.instrument_id,
            "1d",
            cutoff - VOLUME_DAYS * DAY_MS,
            cutoff,
            DAY_MS,
        )
        volume = average_daily_quote_volume(candles, cutoff)
        if volume is None:
            pair.daily_checked = now.date()
            pair.daily_reason = DAILY_HISTORY_INCOMPLETE
            return
        if volume < self.settings.min_quote_volume:
            pair.daily_reason = (
                "30-day average quote volume is below the configured minimum"
            )
        else:
            evidence = await listing_evidence(
                self.client,
                self.storage,
                pair.instrument.symbol,
                pair.instrument_id,
                cutoff,
                self.settings,
            )
            pair.daily_reason = (
                None
                if listing_is_proven(evidence, cutoff, self.settings)
                else "The configured minimum listing age could not be verified"
            )
        pair.daily_checked = now.date()
