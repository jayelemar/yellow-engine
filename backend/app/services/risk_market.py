"""Market-wide evidence calculations for the Spot entry gate."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, localcontext
from statistics import median

from app.services.paper_execution import BookSnapshot
from app.services.risk_engine import RISK_CONTEXT, MarketMetric, MarketRisk, Regime
from app.services.risk_filters import SpotRules
from pydantic import AwareDatetime, BaseModel

D = Decimal
BTC_CAUTION, BTC_HIGH = D("-0.01"), D("-0.02")
BREADTH_CAUTION, BREADTH_HIGH = D("0.60"), D("0.75")
VOLATILITY_CAUTION, VOLATILITY_HIGH = D("0.40"), D("0.60")
PRESSURE_CAUTION, PRESSURE_HIGH = D("0.60"), D("0.70")
CORRELATION_CAUTION, CORRELATION_HIGH = D("0.70"), D("0.85")
BOOK_CAUTION, BOOK_HIGH = D("0.25"), D("0.50")


class PairEvidence(BaseModel):
    book_at: AwareDatetime | None
    bid: Decimal | None
    ask: Decimal | None
    rules: SpotRules | None
    below_depth_floor: bool | None = None
    execution_book: BookSnapshot | None = None
    writer_tenure: str | None = None


@dataclass(frozen=True, slots=True)
class MarketSample:
    symbol: str
    expiry: datetime
    btc_return: Decimal | None = None
    hourly_return: Decimal | None = None
    hourly_closes: tuple[Decimal, ...] = ()
    atr_share: Decimal | None = None
    sell_share: Decimal | None = None
    low_depth: bool | None = None
    wide_spread: bool | None = None


def percent(values: list[bool]) -> Decimal | None:
    return D(sum(values)) / len(values) if values else None


def returns(closes: tuple[Decimal, ...]) -> tuple[Decimal, ...]:
    return tuple((b - a) / a for a, b in zip(closes[:-1], closes[1:], strict=True))


def pearson(x: tuple[Decimal, ...], y: tuple[Decimal, ...]) -> Decimal | None:
    if len(x) != 24 or len(y) != 24:
        return None
    x_mean, y_mean = sum(x) / len(x), sum(y) / len(y)
    x_diff = tuple(value - x_mean for value in x)
    y_diff = tuple(value - y_mean for value in y)
    divisor = (
        sum(value**2 for value in x_diff) * sum(value**2 for value in y_diff)
    ).sqrt()
    if not divisor:
        return None
    return sum(a * b for a, b in zip(x_diff, y_diff, strict=True)) / divisor


def market_assessment(
    lineup: tuple[str, ...],
    samples: list[MarketSample],
    now: datetime,
    expires_at: datetime,
    max_atr_share: Decimal,
) -> MarketRisk:
    by_symbol = {
        row.symbol: row for row in samples if row.symbol in lineup and now < row.expiry
    }
    btc = by_symbol.get("BTCUSDT")
    required = max(3, (len(lineup) * 7 + 9) // 10)
    correlated_required = max(
        3, (sum(symbol != "BTCUSDT" for symbol in lineup) * 7 + 9) // 10
    )
    with localcontext(RISK_CONTEXT):
        breadth = [
            row.hourly_return < 0
            for row in by_symbol.values()
            if row.hourly_return is not None
        ]
        fraction = percent(breadth)
        volatility = [
            row.atr_share > max_atr_share
            for row in by_symbol.values()
            if row.atr_share is not None
        ]
        selling = [
            row.sell_share for row in by_symbol.values() if row.sell_share is not None
        ]
        depth = [
            row.low_depth for row in by_symbol.values() if row.low_depth is not None
        ]
        spread = [
            row.wide_spread for row in by_symbol.values() if row.wide_spread is not None
        ]
        btc_move = btc.btc_return if btc else None
        metrics = {
            "btc_decline": MarketMetric(
                value=btc_move,
                measured=int(btc_move is not None),
                required=1,
                caution=BTC_CAUTION,
                high=BTC_HIGH,
            ),
            "market_decline": MarketMetric(
                value=fraction,
                measured=len(breadth),
                required=required,
                caution=BREADTH_CAUTION,
                high=BREADTH_HIGH,
            ),
            "volatility": MarketMetric(
                value=percent(volatility),
                measured=len(volatility),
                required=required,
                caution=VOLATILITY_CAUTION,
                high=VOLATILITY_HIGH,
            ),
            "selling_pressure": MarketMetric(
                value=median(selling) if selling else None,
                measured=len(selling),
                required=required,
                caution=PRESSURE_CAUTION,
                high=PRESSURE_HIGH,
            ),
            "liquidity": MarketMetric(
                value=percent(depth),
                measured=len(depth),
                required=required,
                caution=BOOK_CAUTION,
                high=BOOK_HIGH,
            ),
            "spreads": MarketMetric(
                value=percent(spread),
                measured=len(spread),
                required=required,
                caution=BOOK_CAUTION,
                high=BOOK_HIGH,
            ),
        }
        if fraction is not None and fraction >= BREADTH_CAUTION:
            reference = returns(btc.hourly_closes) if btc else ()
            correlations = [
                value
                for row in by_symbol.values()
                if row.symbol != "BTCUSDT"
                and (value := pearson(reference, returns(row.hourly_closes)))
                is not None
            ]
            metrics["correlation"] = MarketMetric(
                value=median(correlations) if correlations else None,
                measured=len(correlations),
                required=correlated_required,
                caution=CORRELATION_CAUTION,
                high=CORRELATION_HIGH,
            )

    cautions, highs, missing = [], [], []
    for name, metric in metrics.items():
        value = metric.value
        if metric.measured < metric.required or value is None:
            missing.append(name)
        if value is None:
            continue
        if name == "btc_decline":
            value, caution, high = (
                value.copy_negate(),
                metric.caution.copy_negate(),
                metric.high.copy_negate(),
            )
        else:
            caution, high = metric.caution, metric.high
        if value >= high:
            highs.append(name)
        elif value >= caution:
            cautions.append(name)
    state = Regime.NORMAL
    if highs:
        state = Regime.HIGH_RISK
    elif cautions:
        state = Regime.CAUTION
    elif missing:
        state = Regime.UNAVAILABLE
    return MarketRisk(
        state=state,
        complete=not missing,
        observed_at=now,
        expires_at=min(expires_at, *(row.expiry for row in by_symbol.values()))
        if by_symbol
        else expires_at,
        triggered=tuple(highs + cautions),
        missing=tuple(missing),
        metrics=metrics,
    )
