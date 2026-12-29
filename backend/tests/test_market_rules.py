from dataclasses import replace
from decimal import Decimal

import pytest
from app.core.market_constants import MarketSettings
from app.services.market_rules import (
    DAY_MS,
    REQUIRED_BASES,
    VOLUME_DAYS,
    Book,
    BookGap,
    Candle,
    Instrument,
    average_daily_quote_volume,
    candidate_for,
    instrument_reason,
    listing_is_proven,
    parse_candles,
    parse_instruments,
    select_candidates,
)
from pydantic import ValidationError


def _instrument(base: str, *, quote: str = "USDT", trading: bool = True) -> Instrument:
    return Instrument(base + quote, base, quote, trading)


def _snapshot(
    bids: list[list[str]], asks: list[list[str]], update_id: int = 100
) -> dict[str, object]:
    return {"lastUpdateId": update_id, "bids": bids, "asks": asks}


def _diff(
    first: int,
    last: int,
    *,
    bids: tuple[tuple[str, str], ...] = (),
    asks: tuple[tuple[str, str], ...] = (),
) -> dict[str, object]:
    return {"U": first, "u": last, "b": bids, "a": asks}


def test_exchange_status_spot_permission_quote_and_stablecoin_exclusions():
    instruments = parse_instruments(
        {
            "symbols": [
                {
                    "symbol": base + quote,
                    "baseAsset": base,
                    "quoteAsset": quote,
                    "status": status,
                    "isSpotTradingAllowed": spot,
                }
                for base, quote, status, spot in [
                    ("BTC", "USDT", "TRADING", True),
                    ("ETH", "USDT", "BREAK", True),
                    ("SOL", "USDT", "TRADING", False),
                    ("ZEC", "USDC", "TRADING", True),
                    ("USDC", "USDT", "TRADING", True),
                    ("FDUSD", "USDT", "TRADING", True),
                    ("PAXG", "USDT", "TRADING", True),
                    ("U", "USDT", "TRADING", True),
                    ("牛来", "USDT", "TRADING", True),
                ]
            ]
        }
    )
    settings = MarketSettings()
    assert [instrument_reason(pair, settings) for pair in instruments] == [
        None,
        "market_inactive",
        "market_inactive",
        "quote_not_usdt",
        "stablecoin_base",
        "stablecoin_base",
        "stablecoin_base",
        "stablecoin_base",
        None,
    ]
    assert (
        instrument_reason(instruments[0], MarketSettings(stablecoins={"btc"}))
        == "stablecoin_base"
    )


def test_settings_load_constants_without_environment_overrides(monkeypatch):
    monkeypatch.setenv("MARKET_FAVORITES", '[" zec ", "ada", "牛来"]')
    monkeypatch.setenv("MARKET_MIN_DEPTH", "9000.00000001")
    assert MarketSettings().favorites == {"BTC", "ETH", "SOL", "ZEC"}
    assert MarketSettings().min_depth == Decimal("5000")
    settings = MarketSettings(
        favorites={" zec ", "ada", "牛来"}, min_depth=Decimal("9000.00000001")
    )
    assert settings.favorites == {"ZEC", "ADA", "牛来"}
    assert settings.min_depth == Decimal("9000.00000001")
    with pytest.raises(ValidationError):
        MarketSettings(listing_days=0, stablecoins={"USDC/USDT"}, min_depth="NaN")


def test_listing_cutoff_requires_exchange_evidence_and_is_inclusive():
    settings = MarketSettings()
    cutoff_ms = 100 * DAY_MS
    oldest_required_ms = cutoff_ms - 90 * DAY_MS
    assert listing_is_proven(oldest_required_ms, cutoff_ms, settings)
    assert listing_is_proven(oldest_required_ms - 1, cutoff_ms, settings)
    assert not listing_is_proven(oldest_required_ms + 1, cutoff_ms, settings)
    assert not listing_is_proven(None, cutoff_ms, settings)


def test_recorded_binance_daily_kline_preserves_exact_quote_volume():
    # BTCUSDT /api/v3/klines with interval=1d, startTime=1767225600000, limit=1.
    rows = [
        [
            1767225600000,
            "87648.21000000",
            "88919.45000000",
            "87550.43000000",
            "88839.04000000",
            "6279.57133000",
            1767311999999,
            "552991635.29110020",
            1449281,
            "3123.64536000",
            "275090077.28838170",
            "0",
        ]
    ]
    (candle,) = parse_candles(rows, interval="1d")
    assert candle.open_ms == 1767225600000
    assert candle.open == Decimal("87648.21")
    assert candle.volume == Decimal("6279.57133")
    assert candle.quote_volume == Decimal("552991635.29110020")
    rows[0][6] -= 1
    with pytest.raises(ValueError, match="kline times"):
        parse_candles(rows, interval="1d")


def test_volume_uses_exactly_thirty_contiguous_completed_utc_days():
    cutoff_ms = 100 * DAY_MS
    target_volume = Decimal("5000000")
    candles = [
        Candle(
            cutoff_ms - n * DAY_MS,
            Decimal("1"),
            Decimal("1"),
            Decimal("1"),
            Decimal("1"),
            Decimal("123"),
            target_volume,
        )
        for n in range(1, VOLUME_DAYS + 1)
    ]
    today = replace(candles[0], open_ms=cutoff_ms, quote_volume=Decimal("99999999"))
    assert average_daily_quote_volume([today, *candles], cutoff_ms) == target_volume
    assert average_daily_quote_volume(candles[1:] + [today], cutoff_ms) is None
    assert average_daily_quote_volume(candles[1:] + [candles[1]], cutoff_ms) is None
    conflicting = replace(candles[0], quote_volume=Decimal("1"))
    assert average_daily_quote_volume([*candles, conflicting], cutoff_ms) is None
    candles[0] = replace(candles[0], quote_volume=Decimal("4999999.99999997"))
    assert average_daily_quote_volume(candles, cutoff_ms) == Decimal(
        "4999999.999999999"
    )


def test_ranking_reserves_qualifying_required_bases_and_uses_symbol_ties():
    settings = MarketSettings(favorites={"A20", "ZEC"})
    eligible = [
        candidate_for(_instrument(f"A{n:02}"), Decimal(8_000_000), settings)
        for n in range(24)
    ] + [
        candidate_for(_instrument(base), Decimal(5_000_000), settings)
        for base in REQUIRED_BASES
    ]
    ranked = select_candidates(reversed(eligible))
    assert len(ranked) == 20
    assert [pair.instrument.base_asset for pair in ranked] == [
        *(f"A{n:02}" for n in range(16)),
        "BTC",
        "ETH",
        "SOL",
        "ZEC",
    ]
    assert [pair.instrument.base_asset for pair in ranked if pair.favorite] == ["ZEC"]
    assert eligible[20].favorite
    assert select_candidates([eligible[21], eligible[20]]) == eligible[20:22]
    assert select_candidates([]) == []


def test_book_spread_and_midpoint_window_are_inclusive_and_decimal():
    settings = MarketSettings()
    book = Book.snapshot(
        _snapshot(
            [["999.5", "2"], ["999", "4"], ["998.99999999", "500"]],
            [["1000.5", "2"], ["1001", "4"], ["1001.00000001", "500"]],
        ),
        depth_limit=3,
    )
    measures = book.measure(settings)
    assert measures.reason is None
    assert measures.spread_bps == Decimal("10")
    assert measures.bid_depth == Decimal("5995")
    assert measures.ask_depth == Decimal("6005")

    wide = Book.snapshot(_snapshot([["999.49999999", "10"]], [["1000.50000001", "10"]]))
    assert wide.measure(settings).reason == "spread_too_wide"


def test_depth_at_the_floor_passes_and_shallow_known_book_fails():
    settings = MarketSettings()
    raw = _snapshot([["5000", "1"]], [["5001", "1"]])
    truncated = Book.snapshot(raw, depth_limit=1)
    assert truncated.measure(settings).bid_depth == Decimal("5000")
    assert truncated.measure(settings).reason is None

    shallow_raw = _snapshot([["5000", "0.99999999"]], [["5001", "1"]])
    shallow = Book.snapshot(shallow_raw, depth_limit=2)
    assert shallow.measure(settings).reason == "depth_too_low"
    insufficient = Book.snapshot(shallow_raw, depth_limit=1)
    assert insufficient.measure(settings).reason == "book_depth_incomplete"


def test_book_missing_and_crossed_are_incomplete():
    settings = MarketSettings()
    missing = Book.snapshot(_snapshot([], [["5001", "1"]]), depth_limit=2)
    crossed = Book.snapshot(_snapshot([["5001", "1"]], [["5001", "1"]]), depth_limit=2)
    assert missing.measure(settings).reason == "book_missing"
    assert crossed.measure(settings).reason == "book_crossed"
    assert crossed.measure(settings).spread_bps is None


def test_book_replays_buffer_and_invalidates_on_a_gap():
    settings = MarketSettings()
    raw = _snapshot([["5000", "1"]], [["5001", "1"]])
    book = Book.from_buffered_snapshot(
        raw,
        [
            _diff(97, 100, bids=(("5000", "0"),)),
            _diff(99, 101, bids=(("5000", "2"),)),
            _diff(102, 103, asks=(("5001", "3"),)),
        ],
        depth_limit=2,
    )
    assert book.last_update_id == 103
    assert book.measure(settings).bid_depth == Decimal("10000")
    assert book.measure(settings).ask_depth == Decimal("15003")
    assert not book.apply(_diff(102, 103, bids=(("5000", "0"),)))
    assert not book.apply(_diff(101, 101, asks=(("5001", "0"),)))
    assert book.measure(settings).reason is None
    with pytest.raises(BookGap, match="sequence"):
        book.apply(_diff(105, 105))
    assert book.measure(settings).reason == "book_gap"
    with pytest.raises(BookGap, match="new snapshot"):
        book.apply(_diff(104, 105))
    with pytest.raises(BookGap, match="precedes"):
        Book.from_buffered_snapshot(raw, [_diff(101, 102)], depth_limit=2)

    rebuilt = Book.from_buffered_snapshot(
        _snapshot([["5000", "1"]], [["5001", "1"]], 105),
        [_diff(105, 106)],
        depth_limit=2,
    )
    assert rebuilt.measure(settings).reason is None


def test_truncated_snapshot_cannot_assume_new_best_beyond_original_coverage():
    settings = MarketSettings()
    raw = _snapshot([["5000", "1"]], [["5001", "1"]])
    book = Book.snapshot(raw, depth_limit=1)
    assert book.apply(_diff(101, 101, bids=(("5000", "0"), ("4999.99", "10"))))
    assert book.measure(settings).reason == "book_depth_incomplete"
