"""Synthetic closed candles and current book observations for Phase 5 replay."""

from datetime import datetime
from decimal import Decimal as D

from app.core.market_constants import MARKET_SETTINGS
from app.services.market_ingestion import LivePair, MarketFeed
from app.services.market_rules import INTERVAL_MS, Book, Candle, Instrument
from app.services.market_store import MarketWriter, PublishedPair, epoch_ms
from app.services.market_worker import MarketWorker
from app.services.risk_filters import Lot, Notional, SpotRules
from app.services.strategy_indicators import WINDOW, close_boundary

SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "ZECUSDT")


def synthetic_bar(symbol: str, interval: str, opened: int, index: int) -> Candle:
    mode = {"ETHUSDT": "breakout", "SOLUSDT": "reversion"}.get(symbol, "trend")
    close = D(100)
    width = D("0.5")
    if interval in ("4h", "1h") and mode == "trend":
        close += D("0.05") * index
    if interval == "1h" and mode == "reversion":
        close += 4
        width = D(4)
    if interval == "15m" and mode == "trend":
        close += D("0.005") * index
    bar = Candle(opened, close, close + width, close - width, close, D(1), D(10))

    if interval == "15m":
        if index == 99 and mode == "trend":
            bar = Candle(
                opened,
                D("100.54"),
                D("101.184"),
                D("100.34"),
                D("101.144"),
                D(1),
                D(20),
            )
        elif index == 99 and mode == "breakout":
            bar = Candle(
                opened, D("100.10"), D("101.15"), D("100"), D("101.10"), D(1), D(15)
            )
        elif mode == "reversion" and index == 98:
            bar = Candle(
                opened, D("100"), D("100"), D("97.30"), D("97.50"), D(1), D(10)
            )
        elif mode == "reversion" and index == 99:
            bar = Candle(opened, D("97.5"), D("99.1"), D("97.4"), D("99"), D(1), D(10))
    return bar


def fixture_window(symbol: str, interval: str, cutoff_ms: int) -> tuple[Candle, ...]:
    step = INTERVAL_MS[interval]
    start = close_boundary(cutoff_ms, interval) - WINDOW * step
    return tuple(
        synthetic_bar(symbol, interval, start + i * step, i) for i in range(WINDOW)
    )


class FixtureMarket:
    def __init__(self, now: datetime) -> None:
        self.now = now

    async def candles(
        self, symbol: str, interval: str, start: int, end: int, *, limit: int
    ) -> list:
        step = INTERVAL_MS[interval]
        return [
            [
                row.open_ms,
                str(row.open),
                str(row.high),
                str(row.low),
                str(row.close),
                str(row.volume),
                row.open_ms + step - 1,
                str(row.quote_volume),
                1,
                "0",
                str(row.quote_volume / 2),
                "0",
            ]
            for row in fixture_window(symbol, interval, epoch_ms(self.now))
            if start <= row.open_ms <= end
        ][:limit]


async def fixture_worker(storage: MarketWriter, clock) -> MarketWorker:
    now = clock()
    client = FixtureMarket(now)
    worker = MarketWorker(client, MARKET_SETTINGS, clock=clock)
    catalog = [Instrument(symbol, symbol[:-4], "USDT", True) for symbol in SYMBOLS]
    ids = await storage.instruments(catalog)
    await storage.publish(
        now.date(),
        [
            PublishedPair(
                symbol=row.symbol,
                base_asset=row.base_asset,
                average_quote_volume="12000000",
                rank=i,
            )
            for i, row in enumerate(catalog, start=1)
        ],
        {"fixture": True},
    )
    worker.lineup_day, worker.lineup = await storage.latest_universe()
    live = {row.symbol: LivePair(ids[row.symbol], row, None) for row in catalog}
    feed = MarketFeed(client, storage, MARKET_SETTINGS, clock, live)
    feed.connected = True
    worker.feed = feed
    for pair in live.values():
        await feed.repair_bars(pair)
    refresh_quotes(worker, now)
    return worker


def refresh_quotes(worker: MarketWorker, now: datetime) -> None:
    assert worker.feed is not None
    for symbol, pair in worker.feed.pairs.items():
        close = fixture_window(symbol, "15m", epoch_ms(now))[-1].close
        pair.ticker_price = close
        pair.ticker_at = now
        pair.book = Book.from_buffered_snapshot(
            {
                "lastUpdateId": 1,
                "bids": [[str(close - D("0.01")), "1000"]],
                "asks": [[str(close + D("0.01")), "1000"]],
            },
            [{"U": 1, "u": 2, "b": [], "a": []}],
            depth_limit=1000,
        )
        pair.book_at = now
        pair.metadata_at = now
        pair.risk_rules = SpotRules(
            symbol=symbol,
            observed_at=now,
            trading=True,
            order_types=("LIMIT", "MARKET"),
            base_precision=4,
            quote_precision=3,
            price=Lot(minimum=D(".001"), maximum=D("100000"), step=D(".001")),
            quantity=Lot(minimum=D(".0001"), maximum=D("100"), step=D(".0001")),
            notionals=(Notional(minimum=D("1"), minutes=0),),
        )
        pair.daily_checked = now.date()
