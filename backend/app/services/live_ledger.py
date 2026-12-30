"""Verify exchange evidence and account for the amounts Binance executed."""

from decimal import Decimal, localcontext
from typing import Literal

from app.services.binance_spot import (
    ACTIVE,
    EXCHANGE_TERMINAL,
    SpotFill,
    SpotOrder,
    SpotUnavailable,
)
from app.services.risk_engine import RISK_CONTEXT, ZERO, RiskModel
from app.services.risk_filters import PositiveValue

Role = Literal["entry", "stop", "exit"]


class LiveIntent(RiskModel):
    client_id: str
    symbol: str
    role: Role
    quantity: PositiveValue
    price: PositiveValue | None = None

    @property
    def side(self) -> Literal["BUY", "SELL"]:
        return "BUY" if self.role == "entry" else "SELL"

    @property
    def kind(self) -> Literal["LIMIT", "MARKET", "STOP_LOSS"]:
        if self.role == "stop":
            return "STOP_LOSS"
        return "LIMIT" if self.price is not None else "MARKET"


class FillValue(RiskModel):
    fill: SpotFill
    fee_value: Decimal | None


class ExchangeEvidence(RiskModel):
    order: SpotOrder
    fills: tuple[FillValue, ...]


class Totals(RiskModel):
    base: Decimal = ZERO
    gross: Decimal = ZERO
    cash: Decimal = ZERO
    external_fees: Decimal = ZERO
    quantity: Decimal = ZERO


def check_exchange_order(
    intent: LiveIntent,
    order: SpotOrder,
    fills: tuple[SpotFill, ...],
    *,
    exchange_id: int | None = None,
    allow_external_limit: bool = False,
) -> None:
    # Binance documents client identifiers as unique among open orders.
    # This order must match the durable request as well as the identifier.
    if (
        (
            order.client_id != intent.client_id
            and not (order.status == "CANCELED" and exchange_id == order.exchange_id)
        )
        or (exchange_id is not None and exchange_id != order.exchange_id)
        or order.symbol != intent.symbol
        or order.side != intent.side
        or order.kind != intent.kind
        or order.quantity != intent.quantity
        or order.executed > order.quantity
        or order.status not in ACTIVE | EXCHANGE_TERMINAL
        or (
            intent.kind == "LIMIT"
            and (
                order.price != intent.price
                or (
                    order.time_in_force != "IOC"
                    and not (
                        allow_external_limit
                        and order.status == "FILLED"
                        and order.time_in_force in {"GTC", "FOK"}
                    )
                )
            )
        )
        or (intent.role == "stop" and order.stop != intent.price)
        or (order.status == "FILLED" and order.executed != order.quantity)
        or len(fills) != len({fill.exchange_id for fill in fills})
        or any(
            fill.symbol != intent.symbol
            or fill.order_id != order.exchange_id
            or fill.buyer != (intent.side == "BUY")
            or (
                intent.kind == "LIMIT"
                and intent.price is not None
                and (
                    fill.price > intent.price
                    if intent.side == "BUY"
                    else fill.price < intent.price
                )
            )
            for fill in fills
        )
    ):
        raise SpotUnavailable("Order identity could not be reconciled")
    with localcontext(RISK_CONTEXT):
        if (
            sum((fill.quantity for fill in fills), ZERO) != order.executed
            or sum((fill.quote for fill in fills), ZERO) != order.quote
        ):
            raise SpotUnavailable("Exchange fills are incomplete")


def ledger_totals(values: tuple[FillValue, ...], asset: str) -> Totals:
    base, gross, cash, external, quantity = ZERO, ZERO, ZERO, ZERO, ZERO
    with localcontext(RISK_CONTEXT):
        for observation in values:
            fill = observation.fill
            direction = Decimal(1) if fill.buyer else Decimal(-1)
            base += direction * fill.quantity
            gross -= direction * fill.quote
            cash -= direction * fill.quote
            quantity += fill.quantity
            if fill.fee_asset == asset:
                base -= fill.fee
            elif fill.fee_asset == "USDT":
                cash -= fill.fee
            else:
                external += observation.fee_value or ZERO
    return Totals(
        base=base, gross=gross, cash=cash, external_fees=external, quantity=quantity
    )
