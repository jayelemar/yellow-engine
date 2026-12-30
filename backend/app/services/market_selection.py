import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial

from app.core.market_constants import MarketSettings
from app.services.binance_market import BinanceMarketClient, MarketDataError
from app.services.market_rules import (
    DAY_MS,
    INTERVAL_MS,
    REQUIRED_BASES,
    VOLUME_DAYS,
    Book,
    Candidate,
    Candle,
    Instrument,
    average_daily_quote_volume,
    candidate_for,
    instrument_reason,
    listing_is_proven,
    parse_candles,
    parse_instruments,
    quote_volume_per_ranking_day,
    select_candidates,
)
from app.services.market_store import MarketWriter, PublishedPair, epoch_ms

DISCOVERY_BATCH = 4
CANDLE_PUBLICATION_GRACE_MS = 120_000
REST_RETRY_LIMIT = 3
MAX_REST_WAIT_SECONDS = 120


async def retry_rate_limited[T](request: Callable[[], Awaitable[T]]) -> T:
    for _ in range(REST_RETRY_LIMIT):
        try:
            return await request()
        except MarketDataError as error:
            delay = error.retry_after
            if delay is None or not 0 <= delay <= MAX_REST_WAIT_SECONDS:
                raise
            await asyncio.sleep(max(0.001, delay))
    return await request()


async def closed_history(
    client: BinanceMarketClient,
    storage: MarketWriter,
    symbol: str,
    instrument_id: int,
    interval: str,
    start_ms: int,
    cutoff_ms: int,
    step_ms: int,
    *,
    require_taker_buy_quote: bool = False,
) -> list[Candle]:
    cached = await storage.candle_history(instrument_id, interval, start_ms, cutoff_ms)
    by_open = {candle.open_ms: candle for candle in cached}
    missing = [
        opened_at
        for opened_at in range(start_ms, cutoff_ms, step_ms)
        if opened_at not in by_open
        or (require_taker_buy_quote and by_open[opened_at].taker_buy_quote is None)
    ]
    if missing:
        rows = await retry_rate_limited(
            partial(
                client.candles,
                symbol,
                interval,
                missing[0],
                missing[-1] + step_ms - 1,
                limit=(missing[-1] - missing[0]) // step_ms + 1,
            )
        )
        fetched = [
            candle
            for candle in parse_candles(rows, interval=interval)
            if start_ms <= candle.open_ms < cutoff_ms and candle.open_ms % step_ms == 0
        ]
        await storage.save_candles(instrument_id, interval, fetched)
        for candle in fetched:
            previous = by_open.get(candle.open_ms)
            if previous is None or (
                require_taker_buy_quote
                and previous.taker_buy_quote is None
                and previous.quote_volume == candle.quote_volume
            ):
                by_open[candle.open_ms] = candle
    return [by_open[opened_at] for opened_at in sorted(by_open)]


async def listing_evidence(
    client: BinanceMarketClient,
    storage: MarketWriter,
    symbol: str,
    instrument_id: int,
    cutoff_ms: int,
    settings: MarketSettings,
) -> int | None:
    earliest = await storage.oldest_daily_candle(instrument_id)
    if earliest is not None and listing_is_proven(
        earliest + DAY_MS - 1, cutoff_ms, settings
    ):
        return earliest + DAY_MS - 1
    rows = await retry_rate_limited(
        partial(
            client.candles,
            symbol,
            "1d",
            0,
            cutoff_ms - settings.listing_days * DAY_MS - 1,
            limit=1,
        )
    )
    candles = [
        candle for candle in parse_candles(rows, interval="1d") if candle.volume > 0
    ]
    if not candles:
        return None
    await storage.save_candles(instrument_id, "1d", candles)
    return candles[0].open_ms + DAY_MS - 1


async def discover_universe(
    client: BinanceMarketClient,
    storage: MarketWriter,
    now: datetime,
    settings: MarketSettings,
) -> tuple[list[PublishedPair], dict]:
    cutoff_ms = epoch_ms(datetime.combine(now.date(), datetime.min.time(), tzinfo=UTC))
    instruments = [
        instrument
        for instrument in parse_instruments(
            await retry_rate_limited(client.exchange_info)
        )
        if instrument.quote_asset == "USDT"
    ]
    if not instruments:
        raise MarketDataError("No Spot USDT symbols returned")
    evidence: dict[str, dict] = {}
    eligible_symbols = []
    for instrument in instruments:
        reason = instrument_reason(instrument, settings)
        evidence[instrument.symbol] = {"reason": reason}
        if reason is None:
            eligible_symbols.append(instrument)
    ids = await storage.instruments(eligible_symbols)

    async def assess_history(instrument: Instrument) -> tuple[Candidate | None, bool]:
        symbol = instrument.symbol
        candles = await closed_history(
            client,
            storage,
            symbol,
            ids[symbol],
            "1d",
            cutoff_ms - VOLUME_DAYS * DAY_MS,
            cutoff_ms,
            DAY_MS,
        )
        latest_closed = bool(candles and candles[-1].open_ms == cutoff_ms - DAY_MS)
        latest_pending = not latest_closed and [row.open_ms for row in candles] == list(
            range(cutoff_ms - VOLUME_DAYS * DAY_MS, cutoff_ms - DAY_MS, DAY_MS)
        )
        if latest_pending:
            listed_at = await listing_evidence(
                client,
                storage,
                symbol,
                ids[symbol],
                cutoff_ms,
                settings,
            )
            if not listing_is_proven(listed_at, cutoff_ms, settings):
                evidence[symbol] = {"reason": "listing_age_unproven"}
                return None, False
            if epoch_ms(now) - cutoff_ms < CANDLE_PUBLICATION_GRACE_MS:
                raise MarketDataError("Waiting for a completed daily candle")
            # Zero hourly volume rules out eligibility only when even a valid
            # zero-volume daily candle would leave the 30-day average too low.
            hourly = await closed_history(
                client,
                storage,
                symbol,
                ids[symbol],
                "1h",
                cutoff_ms - DAY_MS,
                cutoff_ms,
                INTERVAL_MS["1h"],
            )
            zero_activity_day = len(hourly) == 24 and all(
                bar.volume == 0 and bar.quote_volume == 0 for bar in hourly
            )
            zero_day_average = quote_volume_per_ranking_day(candles)
            if not zero_activity_day or zero_day_average >= settings.min_quote_volume:
                raise MarketDataError(
                    "The latest daily ranking candle is still unresolved"
                )
            evidence[symbol] = {
                "reason": "low_volume",
                "latest_daily_bar_available": False,
                "latest_day_zero_activity_verified": True,
                "quote_volume_with_zero_day": str(zero_day_average),
            }
            return None, True
        volume = average_daily_quote_volume(candles, cutoff_ms)
        if volume is None or volume < settings.min_quote_volume:
            evidence[symbol] = {
                "reason": "daily_history_incomplete"
                if volume is None
                else "low_volume",
                "average_quote_volume": str(volume) if volume is not None else None,
                "latest_daily_bar_available": latest_closed,
            }
            return None, latest_closed

        listed_at = await listing_evidence(
            client,
            storage,
            symbol,
            ids[symbol],
            cutoff_ms,
            settings,
        )
        qualifies = listing_is_proven(listed_at, cutoff_ms, settings)
        evidence[symbol] = {
            "reason": None if qualifies else "listing_age_unproven",
            "average_quote_volume": str(volume),
            "listing_evidence_ms": listed_at,
        }
        return candidate_for(
            instrument, volume, settings
        ) if qualifies else None, latest_closed

    candidates = []
    newest_day_resolved = False
    for start in range(0, len(eligible_symbols), DISCOVERY_BATCH):
        async with asyncio.TaskGroup() as batch:
            tasks = [
                batch.create_task(assess_history(instrument))
                for instrument in eligible_symbols[start : start + DISCOVERY_BATCH]
            ]
        for task in tasks:
            candidate, latest_resolved = task.result()
            newest_day_resolved |= latest_resolved
            if candidate is not None:
                candidates.append(candidate)
    if eligible_symbols and not newest_day_resolved:
        raise MarketDataError("Latest completed UTC daily candle is unavailable")

    ordered = sorted(
        candidates,
        key=lambda row: (
            row.instrument.base_asset not in REQUIRED_BASES,
            row.average_quote_volume.copy_negate(),
            row.instrument.symbol,
        ),
    )
    qualified = []
    for candidate in ordered:
        symbol = candidate.instrument.symbol
        if len(qualified) == 20:
            evidence[symbol]["reason"] = "below_lineup_cutoff"
            continue
        for depth_limit in (100, 1000, 5000):
            raw = await retry_rate_limited(
                partial(client.depth, symbol, limit=depth_limit)
            )
            book = Book.snapshot(raw, depth_limit=depth_limit)
            measures = book.measure(settings)
            if measures.reason != "book_depth_incomplete":
                break
        evidence[symbol].update(
            {
                "reason": measures.reason,
                "spread_bps": decimal_text(measures.spread_bps),
                "bid_depth": decimal_text(measures.bid_depth),
                "ask_depth": decimal_text(measures.ask_depth),
                "book_update_id": book.last_update_id,
            }
        )
        if measures.reason is None:
            qualified.append(candidate)

    pairs = [
        PublishedPair(
            symbol=candidate.instrument.symbol,
            base_asset=candidate.instrument.base_asset,
            rank=rank,
            average_quote_volume=str(candidate.average_quote_volume),
        )
        for rank, candidate in enumerate(select_candidates(qualified), start=1)
    ]
    return pairs, {
        "cutoff_ms": cutoff_ms,
        "required_bases": sorted(REQUIRED_BASES),
        "settings": {
            "listing_days": settings.listing_days,
            "min_quote_volume": str(settings.min_quote_volume),
            "max_spread_bps": str(settings.max_spread_bps),
            "min_depth": str(settings.min_depth),
            "depth_window_bps": str(settings.depth_window_bps),
            "stablecoins": sorted(settings.stablecoins),
        },
        "symbols": evidence,
    }


def decimal_text(value: Decimal | None) -> str | None:
    return str(value) if value is not None else None
