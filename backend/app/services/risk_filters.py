"""Binance Spot filter inputs for deterministic, pre-execution assessment."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from enum import StrEnum
from math import lcm
from typing import Annotated, NamedTuple

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

D = Decimal
METADATA_MAX_AGE = timedelta(seconds=120)
REFERENCE_MAX_AGE = timedelta(seconds=30)


class EntryIntent(StrEnum):
    PRICED_BUY = "priced_buy"
    MARKET_BUY = "market_buy"
    MARKET_SELL = "market_sell"
    PRICED_SELL = "priced_sell"


class FilterInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)


Value = Annotated[D, Field(ge=0, max_digits=38, decimal_places=18)]
PositiveValue = Annotated[D, Field(gt=0, max_digits=38, decimal_places=18)]


class Lot(FilterInput):
    minimum: Value
    maximum: Value
    step: Value


class Notional(FilterInput):
    minimum: PositiveValue
    maximum: PositiveValue | None = None
    market_minimum: bool = False
    market_maximum: bool = False
    minutes: Annotated[int, Field(ge=0, le=1440)]

    @model_validator(mode="after")
    def valid_range(self) -> Notional:
        if self.maximum is None and self.market_maximum:
            raise ValueError("Market maximum requires a notional cap")
        if self.maximum is not None and self.minimum > self.maximum:
            raise ValueError("Invalid Binance notional range")
        return self


class FilterFailure(NamedTuple):
    code: str
    value: Decimal | None = None
    limit: Decimal | None = None


class PriceBand(FilterInput):
    lower: Annotated[D, Field(gt=0)]
    upper: Annotated[D, Field(gt=0)]
    minutes: Annotated[int, Field(ge=0, le=1440)]


class Reference(FilterInput):
    checked_at: AwareDatetime
    exchange_price: Value | None = None
    exchange_at: AwareDatetime | None = None
    last_price: Value | None = None
    last_at: AwareDatetime | None = None
    average_price: Value | None = None
    average_at: AwareDatetime | None = None
    average_minutes: int | None = None

    def get(self, minutes: int, now: datetime) -> Decimal | None:
        price, observed_at = self.source(minutes)
        if (
            self.checked_at <= now < self.checked_at + REFERENCE_MAX_AGE
            and price is not None
            and price > 0
            and observed_at is not None
            and observed_at <= now < observed_at + REFERENCE_MAX_AGE
        ):
            return price
        return None

    def source(self, minutes: int) -> tuple[Decimal | None, datetime | None]:
        if self.exchange_price is not None:
            return self.exchange_price, self.exchange_at
        if minutes == 0:
            return self.last_price, self.last_at
        if minutes == self.average_minutes:
            return self.average_price, self.average_at
        return None, None


class SpotRules(FilterInput):
    symbol: Annotated[str, Field(pattern=r"^[A-Z0-9]{1,32}$")]
    observed_at: AwareDatetime
    trading: bool
    order_types: tuple[str, ...]
    base_precision: Annotated[int, Field(ge=0, le=18)]
    quote_precision: Annotated[int, Field(ge=0, le=18)]
    price: Lot
    quantity: Lot
    market_quantity: Lot | None = None
    notionals: tuple[Notional, ...]
    bands: tuple[PriceBand, ...] = ()
    sell_bands: tuple[PriceBand, ...] = ()
    max_orders: Annotated[int, Field(ge=1)] | None = None
    max_exchange_orders: Annotated[int, Field(ge=1)] | None = None
    max_position: Value | None = None
    reference: Reference | None = None

    @model_validator(mode="after")
    def valid_filters(self) -> SpotRules:
        if (
            not 0 < self.quantity.minimum <= self.quantity.maximum
            or self.quantity.step <= 0
        ):
            raise ValueError("Invalid Binance LOT_SIZE values")
        if self.market_quantity is not None and not (
            0 <= self.market_quantity.minimum <= self.market_quantity.maximum
            and self.market_quantity.maximum > 0
        ):
            raise ValueError("Invalid Binance MARKET_LOT_SIZE bounds")
        if not self.notionals:
            raise ValueError("Missing Binance notional filters")
        return self

    def current(self, now: datetime) -> bool:
        return self.observed_at <= now < self.observed_at + METADATA_MAX_AGE

    def reference_windows(self, intent: EntryIntent) -> tuple[int, ...]:
        if intent == EntryIntent.PRICED_BUY:
            return tuple(band.minutes for band in self.bands)
        if intent == EntryIntent.PRICED_SELL:
            return tuple(band.minutes for band in self.sell_bands)
        return tuple(
            limit.minutes
            for limit in self.notionals
            if limit.market_minimum or limit.market_maximum
        )

    def valid_until(self, intent: EntryIntent) -> datetime:
        expiry = self.observed_at + METADATA_MAX_AGE
        if self.reference is not None:
            for minutes in self.reference_windows(intent):
                _, observed = self.reference.source(minutes)
                if observed is not None:
                    expiry = min(
                        expiry,
                        observed + REFERENCE_MAX_AGE,
                        self.reference.checked_at + REFERENCE_MAX_AGE,
                    )
        return expiry

    def price_increment(self) -> Decimal:
        return joint_step((D(1).scaleb(-self.quote_precision), self.price.step))

    def price_ceil(self, value: Decimal) -> Decimal:
        step = self.price_increment()
        return (value / step).to_integral_value(rounding=ROUND_CEILING) * step

    def price_floor(self, value: Decimal) -> Decimal:
        step = self.price_increment()
        return (value / step).to_integral_value(rounding=ROUND_FLOOR) * step

    def price_failure(self, value: Decimal) -> FilterFailure | None:
        if value <= 0 or value < self.price.minimum:
            return FilterFailure("exchange_price_filter", value, self.price.minimum)
        if self.price.maximum and value > self.price.maximum:
            return FilterFailure("exchange_price_filter", value, self.price.maximum)
        step = self.price_increment()
        if value % step:
            return FilterFailure("exchange_price_filter", value, step)
        return None


def joint_step(steps: tuple[Decimal, ...]) -> Decimal:
    active = tuple(step for step in steps if step > 0)
    scale = min(step.as_tuple().exponent for step in active)
    integers = [int(step.scaleb(-scale)) for step in active]
    return D(lcm(*integers)).scaleb(scale)


def _integer(value: object) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("Invalid Binance integer")
    return value


def _flag(value: object) -> bool:
    if type(value) is not bool:
        raise ValueError("Invalid Binance flag")
    return value


def _number(value: object) -> Decimal:
    if not isinstance(value, (str, Decimal)) or len(str(value)) > 50:
        raise ValueError("Invalid Binance decimal")
    result = D(value)
    if not result.is_finite() or result < 0:
        raise ValueError("Invalid Binance decimal")
    return result


def _lot(row: dict, prefix: str, step: str) -> Lot:
    lot = Lot(
        minimum=_number(row["min" + prefix]),
        maximum=_number(row["max" + prefix]),
        step=_number(row[step]),
    )
    if lot.maximum and lot.minimum > lot.maximum:
        raise ValueError("Invalid Binance filter range")
    return lot


def parse_spot_rules(
    symbol: dict,
    exchange_filters: list,
    observed_at: datetime,
    *,
    require_sell_bands: bool = False,
) -> SpotRules:
    rows = {}
    for row in symbol["filters"] + exchange_filters:
        kind = row["filterType"]
        if kind in rows:
            raise ValueError("Duplicate Binance filter")
        rows[kind] = row

    # The other recognized filters apply to iceberg, amend, stop, or list orders.
    supported = {
        "PRICE_FILTER",
        "LOT_SIZE",
        "MARKET_LOT_SIZE",
        "MIN_NOTIONAL",
        "NOTIONAL",
        "PERCENT_PRICE",
        "PERCENT_PRICE_BY_SIDE",
        "MAX_NUM_ORDERS",
        "EXCHANGE_MAX_NUM_ORDERS",
        "MAX_POSITION",
        "ICEBERG_PARTS",
        "MAX_NUM_ALGO_ORDERS",
        "MAX_NUM_ICEBERG_ORDERS",
        "TRAILING_DELTA",
        "MAX_NUM_ORDER_AMENDS",
        "MAX_NUM_ORDER_LISTS",
        "EXCHANGE_MAX_NUM_ALGO_ORDERS",
        "EXCHANGE_MAX_NUM_ICEBERG_ORDERS",
        "EXCHANGE_MAX_NUM_ORDER_LISTS",
    }
    if rows.keys() - supported:
        raise ValueError("Unsupported Binance filter")

    notionals = []
    if (row := rows.get("MIN_NOTIONAL")) is not None:
        notionals.append(
            Notional(
                minimum=_number(row["minNotional"]),
                market_minimum=_flag(row["applyToMarket"]),
                minutes=_integer(row["avgPriceMins"]),
            )
        )
    if (row := rows.get("NOTIONAL")) is not None:
        notionals.append(
            Notional(
                minimum=_number(row["minNotional"]),
                maximum=_number(row["maxNotional"]),
                market_minimum=_flag(row["applyMinToMarket"]),
                market_maximum=_flag(row["applyMaxToMarket"]),
                minutes=_integer(row["avgPriceMins"]),
            )
        )

    def percent_bands(side: str) -> tuple[PriceBand, ...]:
        bands = []
        for kind, lower, upper in (
            ("PERCENT_PRICE", "multiplierDown", "multiplierUp"),
            ("PERCENT_PRICE_BY_SIDE", f"{side}MultiplierDown", f"{side}MultiplierUp"),
        ):
            row = rows.get(kind)
            if row is None:
                continue
            if (
                side == "ask"
                and not require_sell_bands
                and lower not in row
                and upper not in row
            ):
                continue
            band = PriceBand(
                lower=_number(row[lower]),
                upper=_number(row[upper]),
                minutes=_integer(row["avgPriceMins"]),
            )
            if band.lower > band.upper:
                raise ValueError("Invalid Binance price band")
            bands.append(band)
        return tuple(bands)

    market_lot = rows.get("MARKET_LOT_SIZE")
    orders = rows.get("MAX_NUM_ORDERS")
    exchange_orders = rows.get("EXCHANGE_MAX_NUM_ORDERS")
    exposure = rows.get("MAX_POSITION")
    return SpotRules(
        symbol=symbol["symbol"],
        observed_at=observed_at,
        trading=symbol["status"] == "TRADING"
        and _flag(symbol["isSpotTradingAllowed"])
        and symbol["quoteAsset"] == "USDT",
        order_types=tuple(symbol["orderTypes"]),
        base_precision=_integer(symbol["baseAssetPrecision"]),
        quote_precision=_integer(symbol["quoteAssetPrecision"]),
        price=_lot(rows["PRICE_FILTER"], "Price", "tickSize"),
        quantity=_lot(rows["LOT_SIZE"], "Qty", "stepSize"),
        market_quantity=_lot(market_lot, "Qty", "stepSize") if market_lot else None,
        notionals=tuple(notionals),
        bands=percent_bands("bid"),
        sell_bands=percent_bands("ask"),
        max_orders=_integer(orders["maxNumOrders"]) if orders else None,
        max_exchange_orders=_integer(exchange_orders["maxNumOrders"])
        if exchange_orders
        else None,
        max_position=_number(exposure["maxPosition"]) if exposure else None,
    )


def filter_size(
    rules: SpotRules,
    intent: EntryIntent,
    price: Decimal,
    budget_quantity: Decimal,
    now: datetime,
    symbol_orders: int | None,
    exchange_orders: int | None,
    symbol_exposure: Decimal | None,
) -> tuple[Decimal | None, FilterFailure | None]:
    market = intent in (EntryIntent.MARKET_BUY, EntryIntent.MARKET_SELL)
    if not rules.trading or ("MARKET" if market else "LIMIT") not in rules.order_types:
        return None, FilterFailure("exchange_intent_unavailable")
    if not market and (failure := rules.price_failure(price)) is not None:
        return None, failure
    for limit, count in (
        (rules.max_orders, symbol_orders),
        (rules.max_exchange_orders, exchange_orders),
    ):
        if limit is not None and (count is None or count >= limit):
            return None, FilterFailure(
                "exchange_order_limit",
                D(count) if count is not None else None,
                D(limit),
            )
    if rules.max_position is not None and intent in (
        EntryIntent.PRICED_BUY,
        EntryIntent.MARKET_BUY,
    ):
        if symbol_exposure is None:
            return None, FilterFailure(
                "exchange_position_evidence_unavailable", limit=rules.max_position
            )
        budget_quantity = min(budget_quantity, rules.max_position - symbol_exposure)

    references = {}
    for minutes in rules.reference_windows(intent):
        reference = rules.reference.get(minutes, now) if rules.reference else None
        if reference is None:
            return None, FilterFailure(
                "exchange_reference_unavailable", limit=D(minutes)
            )
        references[minutes] = reference
    if not market:
        for band in (
            rules.sell_bands if intent == EntryIntent.PRICED_SELL else rules.bands
        ):
            lower = band.lower * references[band.minutes]
            upper = band.upper * references[band.minutes]
            if price < lower:
                return None, FilterFailure("exchange_percent_price", price, lower)
            if price > upper:
                return None, FilterFailure("exchange_percent_price", price, upper)

    lots = [rules.quantity]
    if market:
        if rules.market_quantity is None:
            return None, FilterFailure("exchange_market_lot_unavailable")
        lots.append(rules.market_quantity)
    step = joint_step((D(1).scaleb(-rules.base_precision), *(lot.step for lot in lots)))
    ceiling = min([budget_quantity, *(lot.maximum for lot in lots if lot.maximum)])
    minimums = []
    for limit in rules.notionals:
        if market and not (limit.market_maximum or limit.market_minimum):
            continue
        notional_price = references[limit.minutes] if market else price
        if limit.maximum and (not market or limit.market_maximum):
            ceiling = min(ceiling, limit.maximum / notional_price)
        if not market or limit.market_minimum:
            minimums.append((notional_price, limit.minimum))
    quantity = (ceiling / step).to_integral_value(rounding=ROUND_FLOOR) * step
    minimum = max(step, *(lot.minimum for lot in lots))
    if quantity < minimum:
        return None, FilterFailure("exchange_lot_size", quantity, minimum)
    for reference, floor in minimums:
        measured = quantity * reference
        if measured < floor:
            return None, FilterFailure("exchange_min_notional", measured, floor)
    return quantity, None
