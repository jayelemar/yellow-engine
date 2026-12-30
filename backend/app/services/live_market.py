"""Executable quotes and current order filters from the selected Spot target."""

from asyncio import gather
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import ROUND_FLOOR, Decimal, localcontext

from app.core.market_constants import MARKET_SETTINGS
from app.services.binance_spot import SpotClient, SpotOrder, SpotUnavailable
from app.services.paper_execution import BookSnapshot
from app.services.risk_engine import BPS, RISK_CONTEXT, ZERO
from app.services.risk_filters import (
    EntryIntent,
    Reference,
    SpotRules,
    filter_size,
    joint_step,
    parse_spot_rules,
)


@dataclass(frozen=True, slots=True)
class LiveMarket:
    asset: str
    book: BookSnapshot
    rules: SpotRules
    last_price: Decimal
    max_algo_orders: int | None
    max_exchange_algo_orders: int | None
    asset_limits: dict[str, Decimal] = field(default_factory=dict)

    def permits_entry(self) -> bool:
        return (
            self.rules.trading
            and {"LIMIT", "STOP_LOSS", "MARKET"}.issubset(self.rules.order_types)
            and self.book.spread_bps is not None
            and self.book.spread_bps <= MARKET_SETTINGS.max_spread_bps
            and self.book.bid_depth is not None
            and self.book.bid_depth >= MARKET_SETTINGS.min_depth
            and self.book.ask_depth is not None
            and self.book.ask_depth >= MARKET_SETTINGS.min_depth
        )

    def protection_grid(self, quantity: Decimal) -> Decimal:
        market_lot = self.rules.market_quantity
        if market_lot is None:
            return ZERO
        step = joint_step(
            (
                self.rules.quantity.step,
                market_lot.step,
                Decimal(1).scaleb(-self.rules.base_precision),
            )
        )
        return (quantity / step).to_integral_value(rounding=ROUND_FLOOR) * step

    def sellable(
        self,
        quantity: Decimal,
        now: datetime,
        *,
        limit: Decimal | None = None,
        orders: tuple[SpotOrder, ...] = (),
    ) -> tuple[Decimal | None, str | None]:
        if not self.book.fresh(now) or not self.rules.current(now):
            return None, "exchange_rules_unavailable"
        assert self.book.bid is not None
        with localcontext(RISK_CONTEXT):
            quote_cap = self.asset_limits.get("USDT")
            if quote_cap is not None:
                quantity = min(
                    quantity,
                    quote_cap
                    / max(self.book.bid, self.book.asks[0][0], self.last_price),
                )
            quantity = min(quantity, self.asset_limits.get(self.asset, quantity))
            valid, failure = filter_size(
                self.rules,
                EntryIntent.PRICED_SELL
                if limit is not None
                else EntryIntent.MARKET_SELL,
                limit if limit is not None else self.book.bid,
                quantity,
                now,
                sum(order.symbol == self.rules.symbol for order in orders),
                len(orders),
                None,
            )
        return valid, failure.code if failure else None

    def stop_quantity(
        self,
        quantity: Decimal,
        stop: Decimal,
        now: datetime,
        *,
        orders: tuple[SpotOrder, ...] = (),
    ) -> Decimal | None:
        algo = tuple(
            order
            for order in orders
            if order.kind
            in {"STOP_LOSS", "STOP_LOSS_LIMIT", "TAKE_PROFIT", "TAKE_PROFIT_LIMIT"}
        )
        if (
            "STOP_LOSS" not in self.rules.order_types
            or self.rules.price_failure(stop) is not None
            or stop >= self.last_price
            or (
                self.max_algo_orders is not None
                and sum(order.symbol == self.rules.symbol for order in algo)
                >= self.max_algo_orders
            )
            or (
                self.max_exchange_algo_orders is not None
                and len(algo) >= self.max_exchange_algo_orders
            )
        ):
            return None
        valid, _ = self.sellable(quantity, now, orders=orders)
        if valid is None or valid != self.protection_grid(quantity):
            return None
        # Test the planned trigger too, since the balance must still meet the
        # market floor after an adverse move to the stop.
        for notional in self.rules.notionals:
            if notional.market_minimum and valid * stop < notional.minimum:
                return None
        return valid


def _algo_order_limit(row: dict | None) -> int | None:
    if row is None:
        return None
    count = row["maxNumAlgoOrders"]
    # Binance uses a signed 64-bit integer for both algorithmic order filters.
    if type(count) is not int or not 0 <= count < 2**63:
        raise ValueError("Invalid Binance algorithmic order limit")
    return count


async def market_evidence(client: SpotClient, symbol: str) -> LiveMarket:
    started = datetime.now(UTC)
    information, raw_book, last, average, asset_limits, native = await gather(
        client.exchange_info(symbol),
        client.depth(symbol),
        client.last_trade(symbol),
        client.average(symbol),
        client.asset_limits(symbol),
        client.reference(symbol),
    )
    item, exchange_filters = information
    minutes, average_price, average_at = average
    last_price, last_at = last
    current = datetime.now(UTC)
    window = MARKET_SETTINGS.depth_window_bps / BPS
    try:
        rules = parse_spot_rules(
            item, list(exchange_filters), started, require_sell_bands=True
        )
        bids = tuple((Decimal(price), Decimal(qty)) for price, qty in raw_book["bids"])
        asks = tuple((Decimal(price), Decimal(qty)) for price, qty in raw_book["asks"])
        best_bid, best_ask = bids[0][0], asks[0][0]
        if len(bids) > 100 or len(asks) > 100 or not isinstance(item["baseAsset"], str):
            raise ValueError
        midpoint = (best_ask + best_bid) / 2
        depth = BookSnapshot(
            sequence=int(raw_book["lastUpdateId"]),
            observed_at=started,
            bids=bids,
            asks=asks,
            bid_depth=sum(
                (
                    price * qty
                    for price, qty in bids
                    if price >= best_bid * (1 - window)
                ),
                ZERO,
            ),
            ask_depth=sum(
                (
                    price * qty
                    for price, qty in asks
                    if price <= best_ask * (1 + window)
                ),
                ZERO,
            ),
            spread_bps=(best_ask - best_bid) / midpoint * BPS,
        )
        order_limits = {
            row["filterType"]: row for row in [*item["filters"], *exchange_filters]
        }
        algo = _algo_order_limit(order_limits.get("MAX_NUM_ALGO_ORDERS"))
        exchange_algo = _algo_order_limit(
            order_limits.get("EXCHANGE_MAX_NUM_ALGO_ORDERS")
        )
    except (IndexError, KeyError, TypeError, ValueError, ArithmeticError):
        raise SpotUnavailable("Spot market evidence could not be verified") from None
    rules = rules.model_copy(
        update={
            "reference": Reference(
                checked_at=current,
                exchange_price=native[0] if native else None,
                exchange_at=native[1] if native else None,
                last_price=last_price,
                last_at=last_at,
                average_price=average_price,
                average_at=average_at,
                average_minutes=minutes,
            )
        }
    )
    return LiveMarket(
        item["baseAsset"],
        depth,
        rules,
        last_price,
        algo,
        exchange_algo,
        asset_limits,
    )
