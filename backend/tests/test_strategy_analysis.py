from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest
from app.core.market_constants import MARKET_SETTINGS
from app.services.market_rules import INTERVAL_MS, Candle
from app.services.strategy_analysis import (
    MarketInput,
    Quote,
    Regime,
    Scenario,
    State,
    Strategy,
    cost_plan,
    evaluate,
    market_regime,
    rank_key,
    strategy_checks,
)
from app.services.strategy_indicators import INTERVALS, indicators

from scanner_fixtures import SYMBOLS, fixture_window

STEP = INTERVAL_MS["15m"]


def bars(count=100, *, flat=False):
    return tuple(
        Candle(i * STEP, price, price + 1, price - 1, price, D(1), D(10))
        for i in range(count)
        for price in (D(100 if flat else 100 + i),)
    )


def test_indicators_golden_and_closed_boundaries():
    source = bars(101)
    result = indicators(source[:100], "15m", 100 * STEP)
    last = result.points[-1]
    assert last.ema20 == D("189.5")
    assert last.ema50 == D("174.5")
    assert last.atr == D(2)
    assert last.rsi == D(100)
    assert last.prior_high == D(199)
    assert last.prior_low == D(178)
    assert last.relative_volume == D(1)
    assert abs(last.lower_band - D("177.967437405329203")) < D("1e-14")
    assert indicators(source[1:], "15m", 100 * STEP) is None
    assert indicators(source[:99], "15m", 100 * STEP) is None
    assert indicators(source[:100][::-1], "15m", 100 * STEP) is None
    assert (
        indicators(
            (*source[:99], replace(source[99], high=D("NaN"))), "15m", 100 * STEP
        )
        is None
    )
    assert (
        indicators(
            (*source[:99], replace(source[99], open_ms=99 * STEP + 1)),
            "15m",
            100 * STEP,
        )
        is None
    )


def test_flat_rsi_constant_bands_and_zero_volume_baseline():
    source = tuple(
        replace(row, high=row.close, low=row.close, quote_volume=D(0))
        for row in bars(flat=True)
    )
    last = indicators(source, "15m", 100 * STEP).points[-1]
    assert last.atr == 0
    assert last.rsi == 50
    assert last.lower_band == last.upper_band == 100
    assert last.relative_volume is None


NOW = datetime(2026, 12, 30, 8, 1, tzinfo=UTC)


def synthetic_market(symbol, *, now=NOW):
    cutoff = int(now.timestamp() * 1000)
    windows = {
        interval: indicators(fixture_window(symbol, interval, cutoff), interval, cutoff)
        for interval in INTERVALS
    }
    price = windows["15m"].points[-1].candle.close
    return MarketInput(
        symbol,
        D("12000000"),
        Quote(
            price=price,
            ticker_at=now,
            book_at=now,
            spread_bps=D(2),
            bid_depth=D(20000),
            ask_depth=D(18000),
            expires_at=now + timedelta(seconds=30),
            reason=None,
        ),
        windows,
    )


@pytest.mark.parametrize(
    ("symbol", "strategy"),
    [
        ("BTCUSDT", Strategy.TREND),
        ("ETHUSDT", Strategy.BREAKOUT),
        ("SOLUSDT", Strategy.REVERSION),
    ],
)
def test_independent_strategies_replay_and_signal_reasons(symbol, strategy):
    markets = [synthetic_market(value) for value in SYMBOLS]
    regime = market_regime(markets, NOW)
    market = next(market for market in markets if market.symbol == symbol)
    outcomes = [
        evaluate(value, market, regime, NOW, MARKET_SETTINGS) for value in Strategy
    ]
    replay = [
        evaluate(value, synthetic_market(symbol), regime, NOW, MARKET_SETTINGS)
        for value in Strategy
    ]
    assert [row.model_dump_json() for row in outcomes] == [
        row.model_dump_json() for row in replay
    ]
    ready = next(outcome for outcome in outcomes if outcome.strategy == strategy)
    assert ready.state == State.READY, ready.model_dump()
    assert ready.plan is not None
    assert set(check.code for check in ready.checks) >= {
        "context",
        "setup",
        "trigger",
        "costed_plan",
    }
    assert all(D(0) <= factor <= D(1) for factor in ready.factors.values())
    no_history = evaluate(
        strategy, replace(market, windows={}), regime, NOW, MARKET_SETTINGS
    )
    assert (no_history.state, no_history.reason) == (
        State.INVALIDATED,
        "history_unavailable",
    )

    trigger = market.windows["15m"]
    points = trigger.points
    last = points[-1]
    # Strict crossing fails at equality for the relevant trigger level.
    if strategy == Strategy.TREND:
        candle = replace(last.candle, close=points[-2].candle.high)
    elif strategy == Strategy.BREAKOUT:
        candle = replace(last.candle, close=market.windows["1h"].points[-1].prior_high)
    else:
        candle = last.candle
        last = replace(last, rsi=D(35))
    windows = market.windows | {
        "15m": replace(trigger, points=(*points[:-1], replace(last, candle=candle)))
    }
    pending = evaluate(
        strategy, replace(market, windows=windows), regime, NOW, MARKET_SETTINGS
    )
    assert (pending.state, pending.reason) == (State.DEVELOPING, "trigger_pending")


def test_market_breadth_coverage_and_inclusive_regime_cutoffs():
    markets = [synthetic_market(symbol) for symbol in SYMBOLS]
    assert market_regime(markets, NOW).state == Regime.NORMAL
    assert market_regime(markets[:2], NOW).state == Regime.UNAVAILABLE
    assert market_regime(markets[1:], NOW).state == Regime.UNAVAILABLE
    assert (
        market_regime(markets, NOW + timedelta(seconds=30)).state == Regime.UNAVAILABLE
    )

    btc = markets[0]
    four = btc.windows["4h"]
    previous = four.points[-2]
    last = four.points[-1]
    for fraction, expected in [
        (D(".99"), Regime.CAUTION),
        (D(".98"), Regime.HIGH_RISK),
    ]:
        point = replace(
            last, candle=replace(last.candle, close=previous.candle.close * fraction)
        )
        changed = replace(
            btc,
            windows=btc.windows
            | {
                "4h": replace(four, points=(*four.points[:-1], point)),
            },
        )
        assert market_regime([changed, *markets[1:]], NOW).state == expected
    changed = []
    for market in markets:
        hour = market.windows["1h"]
        last = replace(
            hour.points[-1], candle=replace(hour.points[-1].candle, close=D(90))
        )
        changed.append(
            replace(
                market,
                windows=market.windows
                | {
                    "1h": replace(
                        hour,
                        points=(*hour.points[:-1], last),
                    )
                },
            )
        )
    assert market_regime([*changed[:3], markets[3]], NOW).state == Regime.HIGH_RISK


def test_decimal_fills_independent_caps_price_drift_and_rank_ties():
    args = (D(100), D(100), D(4), D(98), D(105), D(10))
    plan, _ = cost_plan(*args)
    assert plan.buy_fill == D("100.1000")
    assert plan.target_fill == D("104.8950")
    assert plan.stop_fill == D("97.9020")
    assert plan.quantity == D("0.041736192206851246")
    assert plan.stop_loss <= D("0.10")
    assert (
        plan.buy_fill + plan.buy_fill / 1000 - plan.stop_fill + plan.stop_fill / 1000
    ) * (plan.quantity + D(".000000000000000001")) > D("0.10")
    assert plan.gross_target_profit == plan.quantity * 5
    assert plan.net_target_profit == plan.quantity * (D("104.790105") - D("100.2001"))
    assert cost_plan(D(101), *args[1:])[-1].code != "price_drift"
    assert cost_plan(D("101.00001"), *args[1:])[-1].code == "price_drift"
    assert cost_plan(*args[:3], D(100), *args[4:])[-1].code == "price_bounds"
    assert (
        cost_plan(*args[:4], D("100.01"), args[-1])[-1].code == "invalid_fill_geometry"
    )
    assert cost_plan(*args[:4], D("103"), args[-1])[-1].code == "net_reward_risk"
    notional_limited, _ = cost_plan(*args[:3], D("99.80"), *args[4:])
    assert notional_limited.stop_loss < D(".10")
    assert notional_limited.all_in_notional <= D(10)
    assert notional_limited.all_in_notional + notional_limited.buy_fill * D(
        "1.001e-18"
    ) > D(10)
    boundary_plan, _ = cost_plan(
        *args[:4], D(103), D(0), Scenario(fee_bps=0, slippage_bps=0)
    )
    assert boundary_plan.reward_risk == D("1.5")
    rows = [
        (D(".5"), "ZECUSDT", Strategy.BREAKOUT),
        (D(".5"), "BTCUSDT", Strategy.TREND),
        (D(".5"), "BTCUSDT", Strategy.BREAKOUT),
    ]
    assert sorted(rows, key=lambda row: rank_key(*row)) == [rows[2], rows[1], rows[0]]


@pytest.mark.parametrize(
    ("share", "expected"),
    [
        (".001499", "failed"),
        (".0015", "passed"),
        (".02", "passed"),
        (".020001", "failed"),
    ],
)
def test_volatility_and_book_gates_include_exact_bounds(share, expected):
    market = synthetic_market("BTCUSDT")
    regime = market_regime([synthetic_market(symbol) for symbol in SYMBOLS], NOW)
    window = market.windows["15m"]
    last = window.points[-1]
    last = replace(last, atr=last.candle.close * D(share))
    market = replace(
        market,
        windows=market.windows
        | {"15m": replace(window, points=(*window.points[:-1], last))},
        quote=market.quote.model_copy(
            update={
                "spread_bps": MARKET_SETTINGS.max_spread_bps,
                "bid_depth": MARKET_SETTINGS.min_depth,
                "ask_depth": MARKET_SETTINGS.min_depth,
            }
        ),
    )
    result = evaluate(Strategy.TREND, market, regime, NOW, MARKET_SETTINGS)
    checks = {check.code: check.result for check in result.checks}
    assert checks["volatility_limits"] == expected
    assert checks["book_limits"] == "passed"


def test_context_requires_strict_order_and_three_bar_slope_in_both_directions():
    market = synthetic_market("BTCUSDT")
    window = market.windows["4h"]
    for up in (True, False):
        prices = (
            (D(105), D(104), D(103), D(102)) if up else (D(100), D(101), D(102), D(103))
        )
        close, fast, slow, earlier = prices
        points = list(window.points)
        points[-4] = replace(points[-4], ema20=earlier)
        points[-1] = replace(
            points[-1],
            candle=replace(points[-1].candle, close=close),
            ema20=fast,
            ema50=slow,
        )
        variations = [
            (points, "bullish" if up else "bearish"),
            ([*points[:-1], replace(points[-1], ema20=close)], "neutral"),
            ([*points[:-1], replace(points[-1], ema50=fast)], "neutral"),
            ([*points[:-4], replace(points[-4], ema20=fast), *points[-3:]], "neutral"),
        ]
        for bars, expected in variations:
            checks, *_ = strategy_checks(
                Strategy.TREND,
                market.windows
                | {
                    "4h": replace(window, points=tuple(bars)),
                },
            )
            assert checks[0].values["direction"] == expected


def test_inclusive_hourly_setup_boundaries_and_strict_trend_ema_order():
    market = synthetic_market("BTCUSDT")
    hour = market.windows["1h"]
    points = list(hour.points)
    for index in (-3, -2):
        point = points[index]
        points[index] = replace(
            point, candle=replace(point.candle, low=point.ema20 - point.atr)
        )
    last = points[-1]
    edge = last.ema20 - last.atr / 2
    trend = replace(last, candle=replace(last.candle, close=last.ema20, low=edge))

    def setup(strategy, last, *, earlier=None):
        current = points.copy()
        if earlier is not None:
            current[-6] = replace(current[-6], ema20=earlier)
        current[-1] = last
        checks, *_ = strategy_checks(
            strategy,
            market.windows
            | {
                "1h": replace(hour, points=tuple(current)),
            },
        )
        return checks[1].result

    assert setup(Strategy.TREND, trend) == "passed"
    assert setup(Strategy.TREND, replace(trend, ema50=trend.ema20)) == "failed"
    beyond = D("0.0000000000001")
    assert (
        setup(
            Strategy.TREND,
            replace(trend, candle=replace(trend.candle, low=edge - beyond)),
        )
        == "failed"
    )

    for side in (-1, 1):
        close = last.prior_high + side * last.atr / 2
        assert (
            setup(
                Strategy.BREAKOUT,
                replace(last, candle=replace(last.candle, close=close)),
            )
            == "passed"
        )
        assert (
            setup(
                Strategy.BREAKOUT,
                replace(last, candle=replace(last.candle, close=close + side * beyond)),
            )
            == "failed"
        )

    ema_edge = last.ema20 - last.atr / 2
    for bound in (last.prior_low, last.prior_high):
        point = replace(last, candle=replace(last.candle, close=bound))
        assert setup(Strategy.REVERSION, point, earlier=ema_edge) == "passed"
        assert setup(Strategy.REVERSION, point, earlier=ema_edge - beyond) == "failed"
