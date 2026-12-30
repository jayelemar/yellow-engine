from dataclasses import dataclass
from decimal import Context, Decimal, localcontext

from app.services.market_rules import INTERVAL_MS, Candle

WINDOW = 100
INTERVALS = ("4h", "1h", "15m")
ANALYSIS_CONTEXT = Context(prec=80)
ZERO = Decimal(0)


@dataclass(frozen=True, slots=True)
class IndicatorPoint:
    candle: Candle
    ema20: Decimal
    ema50: Decimal | None
    atr: Decimal
    rsi: Decimal
    lower_band: Decimal
    upper_band: Decimal
    prior_high: Decimal
    prior_low: Decimal
    relative_volume: Decimal | None


@dataclass(frozen=True, slots=True)
class IndicatorWindow:
    close_ms: int
    points: tuple[IndicatorPoint, ...]
    recent_closes: tuple[Decimal, ...] = ()


def close_boundary(cutoff_ms: int, interval: str) -> int:
    step = INTERVAL_MS[interval]
    return cutoff_ms // step * step


def valid_candle(candle: Candle) -> bool:
    prices = (candle.open, candle.high, candle.low, candle.close)
    return (
        all(price.is_finite() and price > 0 for price in prices)
        and all(
            value.is_finite() and value >= 0
            for value in (candle.volume, candle.quote_volume)
        )
        and candle.low <= candle.open <= candle.high
        and candle.low <= candle.close <= candle.high
    )


def smooth(values: list[Decimal], period: int, alpha: Decimal) -> list[Decimal | None]:
    result: list[Decimal | None] = [None] * (period - 1)
    level = sum(values[:period], ZERO) / period
    result.append(level)
    for value in values[period:]:
        level += (value - level) * alpha
        result.append(level)
    return result


def relative_strength(gain: Decimal, loss: Decimal) -> Decimal:
    if loss == 0:
        return Decimal(50 if gain == 0 else 100)
    return 100 - 100 / (1 + gain / loss)


def indicators(
    candles: tuple[Candle, ...], interval: str, cutoff_ms: int
) -> IndicatorWindow | None:
    """Return the last six evaluated bars of an exact, ordered 100-bar window."""
    step = INTERVAL_MS[interval]
    end = close_boundary(cutoff_ms, interval)
    start = end - WINDOW * step
    if len(candles) != WINDOW or any(
        row.open_ms != start + i * step or not valid_candle(row)
        for i, row in enumerate(candles)
    ):
        return None

    with localcontext(ANALYSIS_CONTEXT):
        closes = [row.close for row in candles]
        ranges = [candles[0].high - candles[0].low]
        changes = []
        for previous, row in zip(closes, candles[1:], strict=False):
            ranges.append(max(row.high, previous) - min(row.low, previous))
            changes.append(row.close - previous)

        ema20 = smooth(closes, 20, Decimal(2) / 21)
        ema50 = smooth(closes, 50, Decimal(2) / 51)
        wilder = Decimal(1) / 14
        atr = smooth(ranges, 14, wilder)
        gains = smooth([max(ZERO, change) for change in changes], 14, wilder)
        losses = smooth([max(ZERO, -change) for change in changes], 14, wilder)
        points = []
        for i in range(WINDOW - 6, WINDOW):
            rolling = closes[i - 19 : i + 1]
            mean = sum(rolling, ZERO) / 20
            deviation = (
                sum(((value - mean) ** 2 for value in rolling), ZERO) / 20
            ).sqrt()
            preceding = candles[i - 20 : i]
            volume = sum((row.quote_volume for row in preceding), ZERO)
            fast, slow, volatility = ema20[i], ema50[i], atr[i]
            gain, loss = gains[i - 1], losses[i - 1]
            assert fast is not None and slow is not None and volatility is not None
            assert gain is not None and loss is not None
            points.append(
                IndicatorPoint(
                    candle=candles[i],
                    ema20=fast,
                    ema50=slow,
                    atr=volatility,
                    rsi=relative_strength(gain, loss),
                    lower_band=mean - 2 * deviation,
                    upper_band=mean + 2 * deviation,
                    prior_high=max(row.high for row in preceding),
                    prior_low=min(row.low for row in preceding),
                    relative_volume=None
                    if volume == 0
                    else 20 * candles[i].quote_volume / volume,
                )
            )
    return IndicatorWindow(
        end, tuple(points), tuple(closes[-25:]) if interval == "1h" else ()
    )
