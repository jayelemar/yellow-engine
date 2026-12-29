from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_DOWN, Decimal, localcontext
from enum import StrEnum
from typing import Literal

from app.core.market_constants import MarketSettings
from app.services.market_rules import BASIS_POINTS
from app.services.strategy_indicators import ANALYSIS_CONTEXT, IndicatorWindow
from pydantic import BaseModel, ConfigDict, Field

D = Decimal
MIN_ATR_SHARE = D("0.0015")
MAX_ATR_SHARE = D("0.02")
MAX_DRIFT_ATR = D("0.25")
MIN_REWARD_RISK = D("1.5")
SIZE_STEP = D("0.000000000000000001")
STRATEGY_VERSION = 1


class Strategy(StrEnum):
    TREND = "trend_following"
    BREAKOUT = "breakout"
    REVERSION = "mean_reversion"


class State(StrEnum):
    READY = "ready"
    DEVELOPING = "developing"
    INVALIDATED = "invalidated"


class Regime(StrEnum):
    NORMAL = "normal"
    CAUTION = "caution"
    HIGH_RISK = "high_risk"
    UNAVAILABLE = "unavailable"


class Scenario(BaseModel):
    model_config = ConfigDict(frozen=True, validate_default=True, extra="forbid")

    notional_cap: Decimal = Field(default=D(10), gt=0, le=D("1e19"))
    loss_cap: Decimal = Field(default=D("0.10"), gt=0, le=D("1e19"))
    fee_bps: Decimal = Field(default=D(10), ge=0, lt=BASIS_POINTS)
    slippage_bps: Decimal = Field(default=D(5), ge=0, lt=BASIS_POINTS)


SCENARIO = Scenario()


class Quote(BaseModel):
    price: Decimal | None
    ticker_at: datetime | None
    book_at: datetime | None
    spread_bps: Decimal | None
    bid_depth: Decimal | None
    ask_depth: Decimal | None
    expires_at: datetime | None
    reason: str | None

    def current(self, now: datetime) -> bool:
        return (
            self.has_prices()
            and self.reason is None
            and self.ticker_at is not None
            and self.book_at is not None
            and self.expires_at is not None
            and max(self.ticker_at, self.book_at) <= now < self.expires_at
        )

    def has_prices(self) -> bool:
        return (
            self.price is not None
            and self.price.is_finite()
            and self.price > 0
            and all(
                value is not None and value.is_finite() and value >= 0
                for value in (self.spread_bps, self.bid_depth, self.ask_depth)
            )
        )


@dataclass(frozen=True, slots=True)
class MarketInput:
    symbol: str
    average_volume: Decimal
    quote: Quote
    windows: dict[str, IndicatorWindow]


class MarketRegime(BaseModel):
    state: Regime
    measured: int
    required: int
    lineup_size: int
    declining: int
    btc_return: Decimal | None
    declining_fraction: Decimal | None
    expires_at: datetime | None
    measured_returns: dict[str, Decimal]


class Check(BaseModel):
    code: str
    label: str
    result: Literal["passed", "pending", "failed"]
    values: dict[str, Decimal | str | int | bool | None] = Field(default_factory=dict)


class TradePlan(BaseModel):
    reference: Decimal
    trigger_close: Decimal
    max_drift: Decimal
    stop: Decimal
    target: Decimal
    buy_fill: Decimal
    target_fill: Decimal
    stop_fill: Decimal
    quantity: Decimal
    gross_target_profit: Decimal
    net_target_profit: Decimal
    stop_loss: Decimal
    reward_risk: Decimal
    spread_bps: Decimal
    buy_fee: Decimal
    target_fee: Decimal
    stop_fee: Decimal
    all_in_notional: Decimal


class Decision(BaseModel):
    strategy: Strategy
    state: State
    reason: str
    checks: list[Check]
    factors: dict[str, Decimal] = Field(default_factory=dict)
    score: Decimal | None = None
    plan: TradePlan | None = None


def window_return(window: IndicatorWindow) -> Decimal:
    previous, current = window.points[-2:]
    return (current.candle.close - previous.candle.close) / previous.candle.close


def market_regime(
    markets: list[MarketInput], now: datetime, *, lineup_size: int | None = None
) -> MarketRegime:
    size = len(markets) if lineup_size is None else lineup_size
    required = max(3, (size * 7 + 9) // 10)
    returns: dict[str, Decimal] = {}
    expiry: list[datetime] = []
    btc = None
    with localcontext(ANALYSIS_CONTEXT):
        for market in markets:
            if not market.quote.current(now):
                continue
            assert market.quote.expires_at is not None
            hour = market.windows.get("1h")
            if hour is not None:
                returns[market.symbol] = window_return(hour)
                expiry.append(market.quote.expires_at)
            four_hour = market.windows.get("4h")
            if market.symbol == "BTCUSDT" and four_hour is not None:
                btc = window_return(four_hour)
                expiry.append(market.quote.expires_at)
        declining = sum(value < 0 for value in returns.values())
        fraction = D(declining) / len(returns) if returns else None
        state = Regime.UNAVAILABLE
        if btc is not None and fraction is not None and len(returns) >= required:
            if btc <= D("-0.02") or fraction >= D("0.75"):
                state = Regime.HIGH_RISK
            elif btc <= D("-0.01") or fraction >= D("0.60"):
                state = Regime.CAUTION
            else:
                state = Regime.NORMAL
        return MarketRegime(
            state=state,
            measured=len(returns),
            required=required,
            lineup_size=size,
            declining=declining,
            btc_return=btc,
            declining_fraction=fraction,
            expires_at=min(expiry, default=None),
            measured_returns=returns,
        )


def strategy_checks(
    strategy: Strategy, windows: dict[str, IndicatorWindow]
) -> tuple[list[Check], Decimal, Decimal]:
    context = windows["4h"].points
    hour = windows["1h"].points
    entry = windows["15m"].points
    latest = context[-1]
    assert latest.ema50 is not None
    if (
        latest.candle.close > latest.ema20 > latest.ema50
        and latest.ema20 > context[-4].ema20
    ):
        direction = "bullish"
    elif (
        latest.candle.close < latest.ema20 < latest.ema50
        and latest.ema20 < context[-4].ema20
    ):
        direction = "bearish"
    else:
        direction = "neutral"
    hourly = hour[-1]
    assert hourly.ema50 is not None
    previous, trigger = entry[-2:]
    bar = trigger.candle
    buffer = trigger.atr / 4
    common_values = {
        "reference close": bar.close,
        "15m ATR": trigger.atr,
    }

    match strategy:
        case Strategy.TREND:
            allowed_context = "bullish"
            context_ok = direction == allowed_context
            distance = (
                min(
                    abs(point.candle.low - point.ema20) / point.atr
                    for point in hour[-3:]
                    if point.atr > 0
                )
                if any(point.atr > 0 for point in hour[-3:])
                else None
            )
            setup = hourly.candle.close >= hourly.ema20 > hourly.ema50 and any(
                abs(point.candle.low - point.ema20) <= point.atr / 2
                for point in hour[-3:]
            )
            setup_values = {
                "1h close": hourly.candle.close,
                "1h EMA20": hourly.ema20,
                "1h EMA50": hourly.ema50,
                "closest low in ATR": distance,
                "maximum ATR distance": D("0.5"),
            }
            fired = bar.close > max(bar.open, previous.candle.high, trigger.ema20)
            trigger_values = {
                "15m open": bar.open,
                "previous high": previous.candle.high,
                "15m EMA20": trigger.ema20,
            }
            stop = min(point.candle.low for point in entry[-5:]) - buffer
            target = bar.close + D("2.5") * (bar.close - stop)
        case Strategy.BREAKOUT:
            allowed_context = "bullish or neutral"
            context_ok = direction != "bearish"
            level = hourly.prior_high
            distance = abs(hourly.candle.close - level)
            setup = distance <= hourly.atr / 2
            setup_values = {
                "1h close": hourly.candle.close,
                "prior 20-bar high": level,
                "distance": distance,
                "maximum distance": hourly.atr / 2,
            }
            fired = (
                previous.candle.close <= level < bar.close
                and trigger.relative_volume is not None
                and trigger.relative_volume >= D("1.5")
            )
            trigger_values = {
                "previous close": previous.candle.close,
                "breakout level": level,
                "relative quote volume": trigger.relative_volume,
                "minimum relative volume": D("1.5"),
            }
            stop = min(level, bar.low) - buffer
            target = bar.close + D("2.5") * (bar.close - stop)
        case Strategy.REVERSION:
            allowed_context = "neutral"
            context_ok = direction == allowed_context
            change = abs(hourly.ema20 - hour[-6].ema20)
            setup = (
                hourly.prior_low <= hourly.candle.close <= hourly.prior_high
                and change <= hourly.atr / 2
            )
            setup_values = {
                "1h close": hourly.candle.close,
                "prior 20-bar low": hourly.prior_low,
                "prior 20-bar high": hourly.prior_high,
                "five-bar EMA20 change": change,
                "maximum change": hourly.atr / 2,
            }
            fired = (
                previous.candle.close <= previous.lower_band
                and previous.rsi <= 35
                and bar.close > trigger.lower_band
                and trigger.rsi > 35
            )
            trigger_values = {
                "previous close": previous.candle.close,
                "previous lower band": previous.lower_band,
                "previous RSI": previous.rsi,
                "15m lower band": trigger.lower_band,
                "15m RSI": trigger.rsi,
                "RSI threshold": 35,
            }
            stop = min(bar.low, previous.candle.low) - buffer
            target = (hourly.prior_high + hourly.prior_low) / 2

    checks = [
        Check(
            code="context",
            label="4h context",
            result="passed" if context_ok else "failed",
            values={
                "direction": direction,
                "required": allowed_context,
                "4h close": latest.candle.close,
                "EMA20": latest.ema20,
                "EMA50": latest.ema50,
                "EMA20 three bars earlier": context[-4].ema20,
            },
        ),
        Check(
            code="setup",
            label="1h setup",
            result="passed" if setup else "failed",
            values=setup_values,
        ),
        Check(
            code="trigger",
            label="15m trigger",
            result="passed" if fired else "pending",
            values=common_values | trigger_values,
        ),
    ]
    return checks, stop, target


def cost_plan(
    reference: Decimal,
    trigger_close: Decimal,
    atr: Decimal,
    stop: Decimal,
    target: Decimal,
    spread_bps: Decimal,
    scenario: Scenario = SCENARIO,
) -> tuple[TradePlan | None, Check]:
    with localcontext(ANALYSIS_CONTEXT):
        max_drift = atr * MAX_DRIFT_ATR
        values = {
            "reference": reference,
            "trigger close": trigger_close,
            "absolute drift": abs(reference - trigger_close),
            "maximum drift": max_drift,
            "stop": stop,
            "target": target,
            "minimum net reward to risk": MIN_REWARD_RISK,
        }
        reason = "costed_plan"
        if atr <= 0 or abs(reference - trigger_close) > max_drift:
            reason = "price_drift"
        elif not 0 < stop < reference < target:
            reason = "price_bounds"
        else:
            friction = (spread_bps / 2 + scenario.slippage_bps) / BASIS_POINTS
            fee = scenario.fee_bps / BASIS_POINTS
            buy = reference * (1 + friction)
            target_fill = target * (1 - friction)
            stop_fill = stop * (1 - friction)
            paid = buy * (1 + fee)
            profit_per_unit = target_fill * (1 - fee) - paid
            loss_per_unit = paid - stop_fill * (1 - fee)
            if (
                not 0 < stop_fill < buy < target_fill
                or min(profit_per_unit, loss_per_unit) <= 0
            ):
                reason = "invalid_fill_geometry"
            else:
                quantity = min(
                    scenario.notional_cap / paid, scenario.loss_cap / loss_per_unit
                )
                quantity = quantity.quantize(SIZE_STEP, rounding=ROUND_DOWN)
                ratio = profit_per_unit / loss_per_unit
                notional = quantity * paid
                loss = quantity * loss_per_unit
                values["net reward to risk"] = ratio
                if (
                    quantity <= 0
                    or notional > scenario.notional_cap
                    or loss > scenario.loss_cap
                ):
                    reason = "size_invalid"
                elif ratio < MIN_REWARD_RISK:
                    reason = "net_reward_risk"
                else:
                    return TradePlan(
                        reference=reference,
                        trigger_close=trigger_close,
                        max_drift=max_drift,
                        stop=stop,
                        target=target,
                        buy_fill=buy,
                        target_fill=target_fill,
                        stop_fill=stop_fill,
                        quantity=quantity,
                        gross_target_profit=quantity * (target - reference),
                        net_target_profit=quantity * profit_per_unit,
                        stop_loss=loss,
                        reward_risk=ratio,
                        spread_bps=spread_bps,
                        buy_fee=quantity * buy * fee,
                        target_fee=quantity * target_fill * fee,
                        stop_fee=quantity * stop_fill * fee,
                        all_in_notional=notional,
                    ), Check(
                        code=reason,
                        label="Costed trade plan",
                        result="passed",
                        values=values,
                    )
        return None, Check(
            code=reason, label="Costed trade plan", result="failed", values=values
        )


WEIGHTS = {
    "net_target_profit": D("0.20"),
    "evidence_quality": D("0.20"),
    "reward_risk": D("0.15"),
    "liquidity": D("0.10"),
    "spread": D("0.10"),
    "fees": D("0.10"),
    "volatility": D("0.05"),
    "entry_quality": D("0.10"),
}


def book_passes(quote: Quote, settings: MarketSettings) -> bool:
    return (
        quote.spread_bps is not None
        and 0 <= quote.spread_bps <= settings.max_spread_bps
        and quote.bid_depth is not None
        and quote.ask_depth is not None
        and min(quote.bid_depth, quote.ask_depth) >= settings.min_depth
    )


def evaluate(
    strategy: Strategy,
    market: MarketInput,
    regime: MarketRegime,
    now: datetime,
    settings: MarketSettings,
    scenario: Scenario = SCENARIO,
) -> Decision:
    windows = market.windows
    missing = [interval for interval in ("4h", "1h", "15m") if interval not in windows]
    if missing:
        return Decision(
            strategy=strategy,
            state=State.INVALIDATED,
            reason="history_unavailable",
            checks=[
                Check(
                    code="history_unavailable",
                    label="Contiguous closed candle history",
                    result="pending",
                    values={"missing intervals": ", ".join(missing)},
                )
            ],
        )
    with localcontext(ANALYSIS_CONTEXT):
        checks, stop, target = strategy_checks(strategy, windows)
        quote = market.quote
        entry = windows["15m"].points[-1]
        atr_share = entry.atr / entry.candle.close
        book = book_passes(quote, settings)
        gates = [
            (
                "market_unavailable",
                "Current Phase 4 market data",
                quote.current(now),
                {"availability": quote.reason},
            ),
            (
                "book_limits",
                "Spread and depth",
                book,
                {
                    "spread (bps)": quote.spread_bps,
                    "maximum spread (bps)": settings.max_spread_bps,
                    "bid depth": quote.bid_depth,
                    "ask depth": quote.ask_depth,
                    "minimum depth": settings.min_depth,
                },
            ),
            (
                "volatility_limits",
                "15m ATR / close",
                MIN_ATR_SHARE <= atr_share <= MAX_ATR_SHARE,
                {
                    "ATR share": atr_share,
                    "minimum": MIN_ATR_SHARE,
                    "maximum": MAX_ATR_SHARE,
                },
            ),
            (
                "market_regime",
                "Normal market conditions",
                regime.state == Regime.NORMAL
                and regime.expires_at is not None
                and now < regime.expires_at,
                {
                    "regime": regime.state,
                    "BTC 4h return": regime.btc_return,
                    "declining fraction": regime.declining_fraction,
                    "coverage": regime.measured,
                    "required coverage": regime.required,
                    "lineup size": regime.lineup_size,
                },
            ),
        ]
        checks.extend(
            Check(
                code=code,
                label=label,
                result="passed" if ok else "failed",
                values=values,
            )
            for code, label, ok, values in gates
        )
        failed = next(
            (check.code for check in checks if check.result == "failed"), None
        )
        if failed:
            return Decision(
                strategy=strategy, state=State.INVALIDATED, reason=failed, checks=checks
            )
        if checks[2].result == "pending":
            return Decision(
                strategy=strategy,
                state=State.DEVELOPING,
                reason="trigger_pending",
                checks=checks,
            )
        assert quote.price is not None and quote.spread_bps is not None
        assert quote.bid_depth is not None and quote.ask_depth is not None
        plan, cost_check = cost_plan(
            quote.price,
            entry.candle.close,
            entry.atr,
            stop,
            target,
            quote.spread_bps,
            scenario,
        )
        checks.append(cost_check)
        if plan is None:
            return Decision(
                strategy=strategy,
                state=State.INVALIDATED,
                reason=cost_check.code,
                checks=checks,
            )

        candle = entry.candle
        range_ = candle.high - candle.low
        quality = (
            (
                "quality_volume",
                "15m relative quote volume",
                entry.relative_volume is not None and entry.relative_volume >= D("1.5"),
                {"relative quote volume": entry.relative_volume, "minimum": D("1.5")},
            ),
            (
                "quality_body",
                "Bullish candle body",
                range_ > 0
                and candle.close > candle.open
                and candle.close - candle.open >= range_ / 2,
                {"body": candle.close - candle.open, "minimum": range_ / 2},
            ),
            (
                "quality_liquidity",
                "30-day average quote volume",
                market.average_volume >= 2 * settings.min_quote_volume,
                {
                    "average": market.average_volume,
                    "minimum": 2 * settings.min_quote_volume,
                },
            ),
        )
        checks.extend(
            Check(
                code=code,
                label=label,
                result="passed" if ok else "failed",
                values=values,
            )
            for code, label, ok, values in quality
        )
        raw = (
            plan.net_target_profit / (2 * scenario.loss_cap),
            D(sum(item[2] for item in quality)) / 3,
            plan.reward_risk / 3,
            min(quote.bid_depth, quote.ask_depth) / (4 * settings.min_depth),
            1 - quote.spread_bps / settings.max_spread_bps,
            1 - (plan.buy_fee + plan.target_fee) / plan.gross_target_profit,
            1 - atr_share / MAX_ATR_SHARE,
            1 - abs(plan.reference - plan.trigger_close) / plan.max_drift,
        )
        factors = {
            name: max(D(0), min(D(1), value))
            for name, value in zip(WEIGHTS, raw, strict=True)
        }
        score = sum((value * WEIGHTS[name] for name, value in factors.items()), D(0))
        return Decision(
            strategy=strategy,
            state=State.READY,
            reason="ready",
            checks=checks,
            plan=plan,
            factors=factors,
            score=score,
        )


def rank_key(
    score: Decimal, symbol: str, strategy: Strategy
) -> tuple[Decimal, str, Strategy]:
    return score.copy_negate(), symbol, strategy
