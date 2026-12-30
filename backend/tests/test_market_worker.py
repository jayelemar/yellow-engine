import asyncio
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.core.market_constants import MarketSettings
from app.services import market_worker
from app.services.binance_market import MarketDataError
from app.services.market_ingestion import (
    BOOK_LIMIT,
    LIVE_INTERVALS,
    WIDE_BOOK_LIMIT,
    LivePair,
    MarketFeed,
    Trade,
)
from app.services.market_rules import DAY_MS, INTERVAL_MS, Candle, Instrument
from app.services.market_store import PublishedPair, epoch_ms
from app.services.market_worker import MarketWorker
from app.services.risk_filters import Lot, Notional, PriceBand, SpotRules

NOW = datetime(2026, 12, 30, 12, 5, 10, tzinfo=UTC)
INSTRUMENT = Instrument("BTCUSDT", "BTC", "USDT", True)


def depth_event(first: int, last: int, when: datetime) -> dict:
    return {
        "e": "depthUpdate",
        "s": INSTRUMENT.symbol,
        "E": epoch_ms(when),
        "U": first,
        "u": last,
        "b": [["5000", "2"]],
        "a": [["5001", "2"]],
    }


def ticker_event(when: datetime) -> dict:
    return {
        "e": "24hrTicker",
        "s": INSTRUMENT.symbol,
        "E": epoch_ms(when),
        "c": "5000.50",
    }


async def test_reference_stream_absence_uses_only_the_observed_average_window():
    class AveragingClient(HistoryClient):
        async def average_price(self, symbol):
            assert symbol == INSTRUMENT.symbol
            return {"price": "5000", "mins": 5, "closeTime": epoch_ms(NOW)}

    pair = warm_pair(checkpoint=20)
    feed = feed_for(pair, AveragingClient(), History())
    rules = SpotRules(
        symbol=INSTRUMENT.symbol,
        observed_at=NOW,
        trading=True,
        order_types=("LIMIT",),
        base_precision=4,
        quote_precision=2,
        price=Lot(minimum=0, maximum=100000, step="0.01"),
        quantity=Lot(minimum="0.001", maximum=10, step="0.001"),
        bands=(PriceBand(lower="0.9", upper="1.1", minutes=5),),
        notionals=(Notional(minimum=1, minutes=5),),
    )
    pair.risk_rules = rules
    event = {
        "e": "referencePrice",
        "s": INSTRUMENT.symbol,
        "r": "5001",
        "t": epoch_ms(NOW),
    }
    feed.accept_event(event)
    assert pair.risk_reference is not None
    assert str(pair.risk_reference.get(5, NOW)) == "5001"
    feed.accept_event({**event, "r": "4000", "t": epoch_ms(NOW) - 1})
    assert str(pair.risk_reference.get(5, NOW)) == "5001"
    feed.accept_event({**event, "r": None, "t": 0})
    await feed.read_risk_reference(pair, rules)
    assert pair.risk_reference.get(1, NOW) is None
    assert str(pair.risk_reference.get(5, NOW)) == "5000"
    feed.accept_event({**event, "r": "NaN"})
    assert pair.risk_reference is None


def trade_payload(trade_id: int, when: datetime) -> dict:
    return {"a": trade_id, "T": epoch_ms(when), "p": "5000.01", "q": "0.1"}


def bar_payload(interval: str, open_ms: int, *, closed: bool = True) -> dict:
    return {
        "i": interval,
        "x": closed,
        "t": open_ms,
        "T": open_ms + INTERVAL_MS[interval] - 1,
        "o": "5000",
        "h": "5001",
        "l": "4999",
        "c": "5000",
        "v": "1000",
        "q": "5000000",
    }


def rest_bar(interval: str, open_ms: int) -> list:
    row = bar_payload(interval, open_ms)
    return [row[field] for field in ("t", "o", "h", "l", "c", "v", "T", "q")]


class History:
    def __init__(self) -> None:
        self.candles: dict[tuple[int, str, int], Candle] = {}
        self.progress: dict[int, dict[str, int]] = {}
        self.trades: dict[tuple[int, datetime], Trade] = {}

    async def candle_checkpoints(self) -> dict[int, dict[str, int]]:
        return {
            instrument: checkpoints.copy()
            for instrument, checkpoints in self.progress.items()
        }

    async def save_candle_progress(
        self, instrument_id: int, interval: str, opened_ms: int
    ) -> None:
        checkpoints = self.progress.setdefault(instrument_id, {})
        checkpoints[interval] = max(checkpoints.get(interval, 0), opened_ms)

    async def candle_history(
        self, instrument_id: int, interval: str, start_ms: int, cutoff_ms: int
    ) -> list[Candle]:
        return [
            candle
            for (pair, period, opened), candle in self.candles.items()
            if pair == instrument_id
            and period == interval
            and start_ms <= opened < cutoff_ms
        ]

    async def save_candles(
        self, instrument_id: int, interval: str, candles: Iterable[Candle]
    ) -> None:
        for candle in candles:
            self.candles.setdefault((instrument_id, interval, candle.open_ms), candle)

    async def save_trade_observations(
        self, instrument_id: int, trades: dict[datetime, Trade]
    ) -> None:
        for minute, trade in trades.items():
            self.trades[instrument_id, minute] = trade


class HistoryClient:
    def __init__(self) -> None:
        self.book_started = asyncio.Event()
        self.book_released = asyncio.Event()
        self.book_id = 100
        self.candle_requests: list[tuple[str, int, int]] = []
        self.missing_bars: set[tuple[str, int]] = set()
        self.trade_rows: list[dict] = []

    async def depth(self, symbol: str, limit: int) -> dict:
        assert symbol == INSTRUMENT.symbol
        self.book_started.set()
        await self.book_released.wait()
        return {
            "lastUpdateId": self.book_id,
            "bids": [["5000", "2"]],
            "asks": [["5001", "2"]],
        }

    async def candles(
        self, symbol: str, interval: str, start_ms: int, end_ms: int, limit: int
    ) -> list:
        assert symbol == INSTRUMENT.symbol
        self.candle_requests.append((interval, start_ms, limit))
        step = INTERVAL_MS[interval]
        rows = [
            rest_bar(interval, opened)
            for opened in range(start_ms, end_ms + 1, step)
            if (interval, opened) not in self.missing_bars
        ]
        return rows[:limit]

    async def aggregate_trades(
        self, symbol: str, from_id: int, limit: int
    ) -> list[dict]:
        assert symbol == INSTRUMENT.symbol
        return [trade for trade in self.trade_rows if trade["a"] >= from_id][:limit]


def feed_for(
    pair: LivePair, client: HistoryClient, storage: History, now=NOW
) -> MarketFeed:
    return MarketFeed(
        client,
        storage,
        MarketSettings(),
        lambda: now,
        {INSTRUMENT.symbol: pair},
    )


def warm_pair(*, checkpoint: int | None = None) -> LivePair:
    now_ms = epoch_ms(NOW)
    bars = {}
    for interval in LIVE_INTERVALS:
        step = INTERVAL_MS[interval]
        bars[interval] = now_ms // step * step - step
    return LivePair(
        7,
        INSTRUMENT,
        checkpoint,
        metadata_at=NOW,
        ticker_at=NOW,
        daily_checked=NOW.date(),
        closed_through=bars,
    )


async def test_book_recovery_keeps_contiguous_crossings_and_drops_failed_sync():
    client = HistoryClient()
    client.book_released.set()
    pair = warm_pair()
    feed = feed_for(pair, client, History())
    feed.accept_event(depth_event(100, 100, NOW))
    feed.accept_event(
        {
            **depth_event(101, 101, NOW),
            "b": [["5000", "0"], ["4900", "2"]],
        }
    )
    feed.accept_event(depth_event(102, 102, NOW + timedelta(milliseconds=100)))
    await feed.repair_book(pair)
    assert [(point.sequence, point.bid) for point in pair.executable_bids] == [
        (101, Decimal(4900)),
        (102, Decimal(5000)),
    ]
    invalid = warm_pair()
    feed = feed_for(invalid, client, History())
    feed.accept_event(depth_event(100, 101, NOW))
    feed.accept_event(depth_event(103, 103, NOW))
    await feed.repair_book(invalid)
    assert invalid.book is None and not invalid.executable_bids


async def test_buffered_depth_recovery_uses_advancing_events_and_invalidates_on_gap():
    client = HistoryClient()
    pair = warm_pair()
    feed = feed_for(pair, client, History())
    feed.accept_event(depth_event(98, 100, NOW - timedelta(seconds=3)))
    rebuilding = asyncio.create_task(feed.repair_book(pair))
    await client.book_started.wait()
    assert pair.availability(NOW, feed.settings)[0] == "Order book is resynchronizing"
    advance_at = NOW - timedelta(seconds=2)
    feed.accept_event(depth_event(99, 101, advance_at))
    feed.accept_event(depth_event(98, 100, NOW - timedelta(seconds=1)))
    client.book_released.set()
    await rebuilding
    assert pair.availability(NOW, feed.settings) == (None, advance_at)

    # A repeated sequence cannot extend the lifetime of the current book.
    feed.accept_event(depth_event(99, 101, NOW))
    assert pair.availability(NOW, feed.settings) == (None, advance_at)
    feed.accept_event(depth_event(103, 103, NOW))
    assert pair.availability(NOW, feed.settings)[0] == "Order book is resynchronizing"
    await feed.repair_book(pair)
    assert pair.book is None

    client.book_id = 103
    await feed.repair_book(pair)
    assert pair.availability(NOW, feed.settings)[0] == "Order book is resynchronizing"
    feed.accept_event(depth_event(104, 104, NOW))
    assert pair.availability(NOW, feed.settings) == (None, NOW)


async def test_live_book_requests_wider_snapshot_when_visible_depth_is_insufficient():
    class DenseBook(HistoryClient):
        def __init__(self):
            super().__init__()
            self.limits: list[int] = []

        async def depth(self, symbol: str, limit: int) -> dict:
            assert symbol == INSTRUMENT.symbol
            self.limits.append(limit)
            bids = []
            asks = []
            for tick in range(BOOK_LIMIT):
                offset = Decimal(tick).scaleb(-3)
                bids.append([str(Decimal("5000") - offset), "0.000001"])
                asks.append([str(Decimal("5001") + offset), "0.000001"])
            if limit > BOOK_LIMIT:
                bids.append(["4998", "2"])
                asks.append(["5003", "2"])
            return {"lastUpdateId": self.book_id, "bids": bids, "asks": asks}

    client = DenseBook()
    pair = warm_pair()
    feed = feed_for(pair, client, History())
    feed.accept_event({**depth_event(100, 101, NOW), "b": [], "a": []})
    await feed.repair_book(pair)
    assert pair.availability(NOW, feed.settings) == (
        "Order book depth is incomplete",
        NOW,
    )

    await feed.repair_book(pair)
    assert pair.availability(NOW, feed.settings)[0] == "Order book is resynchronizing"
    client.book_id = 102
    feed.accept_event({**depth_event(102, 103, NOW), "b": [], "a": []})
    await feed.repair_book(pair)
    assert client.limits == [BOOK_LIMIT, WIDE_BOOK_LIMIT]
    assert pair.availability(NOW, feed.settings) == (None, NOW)


async def test_disconnect_clears_connection_and_new_feed_requires_snapshot(monkeypatch):
    class StopAfterReconnect(Exception):
        pass

    class DisconnectingClient(HistoryClient):
        async def stream(self, symbols):
            assert symbols == (INSTRUMENT.symbol,)
            yield ticker_event(NOW)
            assert worker.feed.connected
            yield depth_event(102, 102, NOW)
            raise MarketDataError("simulated Binance disconnect")

    class SubscriberStorage(History):
        async def instruments(self, instruments):
            assert instruments == [INSTRUMENT]
            return {INSTRUMENT.symbol: 7}

        async def pair_checkpoints(self):
            return {7: 20}

    feeds: list[MarketFeed] = []
    client = DisconnectingClient()
    storage = SubscriberStorage()
    previous_bar = epoch_ms(NOW.replace(second=0)) - 160 * INTERVAL_MS["1m"]
    await storage.save_candle_progress(7, "1m", previous_bar)
    client.book_released.set()
    worker = MarketWorker(client, MarketSettings(), clock=lambda: NOW)
    worker.lineup_day = NOW.date()
    worker.lineup = [
        PublishedPair(
            symbol=INSTRUMENT.symbol,
            base_asset=INSTRUMENT.base_asset,
            average_quote_volume="5000000",
            rank=1,
        )
    ]

    async def consume_feed(feed):
        feeds.append(feed)
        pair = feed.pairs[INSTRUMENT.symbol]
        if len(feeds) == 2:
            assert worker.last_connected
            assert not feed.connected
            assert pair.book is None
            assert pair.book_at is None
            assert pair.ticker_at is None
            assert pair.checkpoint == 20
            assert pair.closed_through["1m"] == previous_bar
            raise StopAfterReconnect
        feed.accept_event(depth_event(100, 101, NOW))
        await feed.repair_book(pair)
        assert pair.book_at == NOW
        await feed.receive()

    async def finish_backoff(wait, **options):
        assert options == {"timeout": 1}
        wait.close()
        raise TimeoutError

    monkeypatch.setattr(worker, "follow_feed", consume_feed)
    monkeypatch.setattr(worker, "paper_instruments", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        market_worker, "asyncio", SimpleNamespace(wait_for=finish_backoff)
    )
    with pytest.raises(StopAfterReconnect):
        await worker.ingest(storage)
    assert len(feeds) == 2
    assert not feeds[0].connected


async def test_history_remains_incomplete_until_startup_candle_gap_is_repaired():
    client = HistoryClient()
    storage = History()
    pair = warm_pair()
    pair.closed_through.clear()
    feed = feed_for(pair, client, storage)
    step = INTERVAL_MS["1m"]
    cutoff = epoch_ms(NOW) // step * step
    missing = cutoff - 2 * step
    client.missing_bars.add(("1m", missing))
    pair.accept_bar(bar_payload("1m", cutoff, closed=False))
    pair.accept_bar(bar_payload("1m", cutoff - step))
    await feed.repair_bars(pair)
    assert pair.closed_through.get("1m", 0) < missing
    assert (pair.instrument_id, "1m", cutoff - step) in storage.candles
    assert (pair.instrument_id, "1m", cutoff) not in storage.candles

    client.missing_bars.clear()
    await feed.repair_bars(pair)
    assert pair.closed_through["1m"] == cutoff - step
    assert (pair.instrument_id, "1m", missing) in storage.candles


async def test_long_outage_recovers_from_persisted_bar_without_skipping_old_gap():
    client = HistoryClient()
    storage = History()
    pair = warm_pair()
    step = INTERVAL_MS["1m"]
    cutoff = epoch_ms(NOW) // step * step
    prior = cutoff - 152 * step
    missing = prior + step
    await storage.save_candle_progress(pair.instrument_id, "1m", prior)
    assert await storage.candle_checkpoints() == {pair.instrument_id: {"1m": prior}}
    pair.closed_through["1m"] = prior
    client.missing_bars.add(("1m", missing))
    client.book_released.set()
    feed = feed_for(pair, client, storage)
    feed.accept_event(depth_event(100, 101, NOW))
    await feed.repair_book(pair)
    pair.accept_bar(bar_payload("1m", cutoff - step))

    await feed.repair_bars(pair)
    assert pair.closed_through["1m"] == prior
    assert storage.progress[pair.instrument_id]["1m"] == prior
    assert feed.pairs[INSTRUMENT.symbol].availability(NOW, feed.settings) == (
        "1m candle history is incomplete",
        NOW,
    )

    client.missing_bars.clear()
    for _ in range(3):
        if pair.closed_through["1m"] == cutoff - step:
            break
        await feed.repair_bars(pair)

    assert client.candle_requests[0][:2] == ("1m", missing)
    assert all(limit <= 100 for _, _, limit in client.candle_requests)
    assert storage.progress[pair.instrument_id]["1m"] == cutoff - step
    assert pair.availability(NOW, feed.settings) == (None, NOW)
    assert {
        opened
        for instrument, interval, opened in storage.candles
        if instrument == pair.instrument_id and interval == "1m"
    } == set(range(missing, cutoff, step))


@pytest.mark.parametrize(
    "scenario",
    [
        "hourly trading",
        "no hourly trading",
        "zero-volume day qualifies",
        "depth rate limit",
    ],
)
async def test_daily_refresh_retries_with_cached_evidence(monkeypatch, scenario):
    now = datetime(2026, 12, 30, 0, 2, 1, tzinfo=UTC)
    cutoff = epoch_ms(now) // DAY_MS * DAY_MS
    most_recent = cutoff - DAY_MS
    zero_activity = scenario in ("no hourly trading", "zero-volume day qualifies")
    waits_for_daily = scenario in ("hourly trading", "zero-volume day qualifies")

    class StopRefresh(Exception):
        pass

    class DiscoveryStorage(History):
        def __init__(self):
            super().__init__()
            self.publications: list[tuple[date, list[PublishedPair]]] = []

        async def instruments(self, instruments):
            return {
                instrument.symbol: index for index, instrument in enumerate(instruments)
            }

        async def oldest_daily_candle(self, instrument_id):
            return cutoff - 100 * DAY_MS

        async def publish(self, day, pairs, evidence):
            assert evidence["cutoff_ms"] == cutoff
            self.publications.append((day, pairs))
            return True

    class DiscoveryClient(HistoryClient):
        def __init__(self):
            super().__init__()
            self.delayed = scenario != "depth rate limit"
            self.checked_hourly_activity = False
            self.depth_requests: list[str] = []

        async def exchange_info(self):
            return {
                "symbols": [
                    {
                        "symbol": base + "USDT",
                        "baseAsset": base,
                        "quoteAsset": "USDT",
                        "status": "TRADING",
                        "isSpotTradingAllowed": True,
                    }
                    for base in ("BTC", "ETH")
                ]
            }

        async def candles(self, symbol, interval, start_ms, end_ms, limit):
            if interval == "1h":
                assert symbol == "ETHUSDT"
                assert (start_ms, end_ms, limit) == (most_recent, cutoff - 1, 24)
                self.checked_hourly_activity = True
                rows = [
                    rest_bar(interval, opened)
                    for opened in range(start_ms, end_ms + 1, INTERVAL_MS[interval])
                ]
                if zero_activity:
                    for row in rows:
                        row[5] = row[7] = "0"
                return rows
            assert interval == "1d"
            rows = []
            for opened in range(start_ms, end_ms + 1, DAY_MS):
                row = rest_bar(interval, opened)
                if symbol == "ETHUSDT" and opened == most_recent:
                    if self.delayed:
                        continue
                    if zero_activity:
                        row[5] = row[7] = "0"
                elif symbol == "ETHUSDT" and scenario == "zero-volume day qualifies":
                    row[7] = "6000000"
                rows.append(row)
            return rows[:limit]

        async def depth(self, symbol, limit):
            assert symbol in ("BTCUSDT", "ETHUSDT")
            self.depth_requests.append(symbol)
            if (
                scenario == "depth rate limit"
                and symbol == "ETHUSDT"
                and self.depth_requests.count(symbol) == 1
            ):
                raise MarketDataError("simulated rate limit", retry_after=0.001)
            return {
                "lastUpdateId": self.book_id,
                "bids": [["5000", "2"]],
                "asks": [["5001", "2"]],
            }

    client = DiscoveryClient()
    storage = DiscoveryStorage()
    settings = MarketSettings()
    worker = MarketWorker(client, settings, clock=lambda: now)
    previous = now.date() - timedelta(days=1)
    worker.lineup_day = previous
    former_lineup = [
        PublishedPair(
            symbol="ETHUSDT", base_asset="ETH", average_quote_volume="5000000", rank=1
        )
    ]
    worker.lineup = former_lineup
    retries = 0

    async def after_attempt(seconds):
        nonlocal now, retries
        if storage.publications:
            raise StopRefresh
        assert waits_for_daily
        assert worker.lineup_day == previous
        assert worker.lineup == former_lineup
        assert (0, "1d", most_recent) in storage.candles
        assert (1, "1d", most_recent) not in storage.candles
        retries += 1
        assert retries <= 2
        now += timedelta(seconds=seconds)
        if retries == 2:
            client.delayed = False

    monkeypatch.setattr(market_worker, "asyncio", SimpleNamespace(sleep=after_attempt))
    with pytest.raises(StopRefresh):
        await worker.refresh(storage)

    assert client.checked_hourly_activity == (scenario != "depth rate limit")
    assert retries == (2 if waits_for_daily else 0)
    ((published_day, pairs),) = storage.publications
    assert published_day == now.date()
    expected = [("BTCUSDT", 1)]
    if scenario == "zero-volume day qualifies":
        expected = [("ETHUSDT", 1), ("BTCUSDT", 2)]
        assert Decimal(pairs[0].average_quote_volume) == Decimal("5800000")
    elif scenario != "no hourly trading":
        expected.append(("ETHUSDT", 2))
    assert [(pair.symbol, pair.rank) for pair in pairs] == expected
    if scenario == "depth rate limit":
        assert client.depth_requests == ["BTCUSDT", "ETHUSDT", "ETHUSDT"]


async def test_retained_pair_is_unavailable_below_daily_quote_volume_minimum():
    class LowVolumeClient(HistoryClient):
        async def candles(self, symbol, interval, start_ms, end_ms, limit):
            rows = await super().candles(symbol, interval, start_ms, end_ms, limit)
            assert interval == "1d"
            rows[0][7] = "4999999"
            return rows

    client = LowVolumeClient()
    client.book_released.set()
    pair = warm_pair()
    pair.daily_checked = NOW.date() - timedelta(days=1)
    feed = feed_for(pair, client, History())
    feed.accept_event(depth_event(100, 101, NOW))
    await feed.repair_book(pair)
    assert (
        pair.availability(NOW, feed.settings)[0]
        == "Waiting for current daily eligibility data"
    )

    await feed.repair_daily(pair)
    assert pair.daily_checked == NOW.date()
    assert pair.availability(NOW, feed.settings) == (
        "30-day average quote volume is below the configured minimum",
        NOW,
    )


async def test_trade_gap_repairs_contiguous_history_and_rejects_old_duplicates():
    client = HistoryClient()
    storage = History()
    pair = warm_pair(checkpoint=20)
    feed = feed_for(pair, client, storage)
    gap_target = Trade.parse(trade_payload(24, NOW))
    pair.accept_trade(gap_target)
    pair.accept_trade(Trade.parse(trade_payload(19, NOW)))
    assert pair.checkpoint == 20
    assert pair.pending_trade == gap_target

    client.trade_rows = [
        trade_payload(21, NOW - timedelta(minutes=3)),
        trade_payload(23, NOW - timedelta(minutes=1)),
    ]
    await feed.repair_trades(pair)
    assert pair.checkpoint == 21
    assert pair.pending_trade == gap_target

    client.trade_rows.insert(1, trade_payload(22, NOW - timedelta(minutes=2)))
    await feed.repair_trades(pair)
    assert pair.checkpoint == 24
    assert pair.pending_trade is None
    assert {trade.trade_id for trade in storage.trades.values()} >= {21, 22, 23}
    pair.accept_trade(Trade.parse(trade_payload(21, NOW)))
    assert pair.checkpoint == 24
    assert pair.latest_trade == gap_target


async def test_failed_trade_backfill_write_keeps_the_gap_and_checkpoint():
    class InterruptedStorage(History):
        reachable = False

        async def save_trade_observations(
            self, instrument_id: int, trades: dict[datetime, Trade]
        ) -> None:
            if not self.reachable:
                raise OSError("simulated interrupted write")
            await super().save_trade_observations(instrument_id, trades)

    client = HistoryClient()
    storage = InterruptedStorage()
    pair = warm_pair(checkpoint=20)
    feed = feed_for(pair, client, storage)
    pair.accept_trade(Trade.parse(trade_payload(23, NOW)))
    client.trade_rows = [
        trade_payload(21, NOW - timedelta(minutes=2)),
        trade_payload(22, NOW - timedelta(minutes=1)),
    ]
    with pytest.raises(OSError, match="simulated interrupted write"):
        await feed.repair_trades(pair)
    assert pair.checkpoint == 20
    assert pair.pending_trade is not None
    storage.reachable = True
    await feed.repair_trades(pair)
    assert pair.checkpoint == 23
    assert pair.pending_trade is None
    assert {trade.trade_id for trade in storage.trades.values()} >= {21, 22}


async def test_live_trade_flush_keeps_arrivals_during_in_flight_write(monkeypatch):
    class StopStatus(Exception):
        pass

    now_minute = NOW.replace(second=0, microsecond=0)
    earlier = now_minute - timedelta(minutes=2)
    previous = now_minute - timedelta(minutes=1)
    pair = warm_pair(checkpoint=20)
    client = HistoryClient()
    client.book_released.set()
    writes: list[tuple[int, dict[datetime, int]]] = []
    saving = asyncio.Event()
    release_write = asyncio.Event()

    class StatusStorage(History):
        async def save_status(
            self,
            connection,
            now,
            pairs,
            observations,
            trades=None,
            *,
            evaluate=None,
            still_connected=None,
        ):
            assert connection == "connected"
            assert now == NOW
            (status,) = pairs
            if not writes:
                saving.set()
                await release_write.wait()
            writes.append(
                (
                    status["last_trade_id"],
                    {
                        minute: row.trade_id
                        for minute, row in trades[pair.instrument_id].items()
                    },
                )
            )

    storage = StatusStorage()
    feed = feed_for(pair, client, storage)
    feed.connected = True
    feed.accept_event(depth_event(100, 101, NOW))
    await feed.repair_book(pair)
    for trade_id, occurred in [(21, earlier), (22, earlier), (23, previous)]:
        pair.accept_trade(Trade.parse(trade_payload(trade_id, occurred)))
    worker = MarketWorker(client, feed.settings, clock=lambda: NOW)
    worker.feed = feed
    worker.lineup_day = NOW.date()
    monkeypatch.setattr(worker, "execute_paper", AsyncMock())

    async def sleep(seconds):
        if len(writes) == 2:
            raise StopStatus

    monkeypatch.setattr(market_worker, "asyncio", SimpleNamespace(sleep=sleep))
    persisting = asyncio.create_task(worker.persist_status(storage))
    try:
        async with asyncio.timeout(2):
            await saving.wait()
            pair.accept_trade(
                Trade.parse(trade_payload(24, previous + timedelta(seconds=5)))
            )
            pair.accept_trade(Trade.parse(trade_payload(25, NOW)))
            release_write.set()
            with pytest.raises(StopStatus):
                await persisting
    finally:
        if not persisting.done():
            persisting.cancel()
            await asyncio.gather(persisting, return_exceptions=True)
    assert writes == [
        (23, {earlier: 22, previous: 23}),
        (25, {previous: 24, now_minute: 25}),
    ]


async def test_refresh_catches_up_retries_and_publishes_once_per_day(monkeypatch):
    class StopRefresh(Exception):
        pass

    class Storage:
        def __init__(self) -> None:
            self.days: list[date] = []

        async def publish(self, day, pairs, evidence):
            assert pairs == []
            assert evidence["day"] == day
            self.days.append(day)
            return True

    storage = Storage()
    current = NOW
    discovery: list[date] = []
    delays: list[int] = []

    async def discover(_client, _storage, now, _settings):
        discovery.append(now.date())
        if len(discovery) == 1:
            raise MarketDataError("simulated snapshot failure")
        return [], {"day": now.date()}

    async def sleep(seconds):
        nonlocal current
        delays.append(seconds)
        if len(delays) == 3:
            current += timedelta(days=1)
        elif len(delays) == 4:
            raise StopRefresh

    worker = MarketWorker(
        HistoryClient(),
        MarketSettings(),
        clock=lambda: current,
    )
    monkeypatch.setattr(market_worker, "discover_universe", discover)
    monkeypatch.setattr(market_worker, "asyncio", SimpleNamespace(sleep=sleep))
    worker.lineup_day = NOW.date() - timedelta(days=1)
    with pytest.raises(StopRefresh):
        await worker.refresh(storage)
    tomorrow = NOW.date() + timedelta(days=1)
    assert discovery == [NOW.date(), NOW.date(), tomorrow]
    assert storage.days == [NOW.date(), tomorrow]
    assert worker.lineup_day == tomorrow
