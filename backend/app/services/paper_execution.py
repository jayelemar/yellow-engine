"""Deterministic Paper matching, accounting, and position protection."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, localcontext

from app.services.risk_engine import BPS, RISK_CONTEXT, ZERO, RiskModel, Sizing
from app.services.risk_filters import (
    EntryIntent,
    PositiveValue,
    SpotRules,
    filter_size,
)
from pydantic import AwareDatetime, model_validator

D = Decimal
MONEY_STEP = D("1e-18")
BOOK_AGE = timedelta(seconds=30)
ENTRY_INTERVAL = timedelta(minutes=15)


class BookSnapshot(RiskModel):
    sequence: int
    observed_at: AwareDatetime
    bids: tuple[tuple[PositiveValue, PositiveValue], ...]
    asks: tuple[tuple[PositiveValue, PositiveValue], ...]
    bid_depth: Decimal | None
    ask_depth: Decimal | None
    spread_bps: Decimal | None

    @model_validator(mode="after")
    def validate_levels(self) -> BookSnapshot:
        bids = tuple(price for price, _ in self.bids)
        asks = tuple(price for price, _ in self.asks)
        if (
            any(left <= right for left, right in zip(bids, bids[1:], strict=False))
            or any(left >= right for left, right in zip(asks, asks[1:], strict=False))
            or (bids and asks and bids[0] >= asks[0])
        ):
            raise ValueError("Invalid executable book")
        return self

    def fresh(self, now: datetime) -> bool:
        return self.observed_at <= now < self.observed_at + BOOK_AGE

    @property
    def bid(self) -> Decimal | None:
        return self.bids[0][0] if self.bids else None


class PaperFill(RiskModel):
    quantity: Decimal
    price: Decimal
    gross: Decimal
    fee: Decimal


class Execution(RiskModel):
    requested: Decimal
    fills: tuple[PaperFill, ...] = ()
    reason: str | None = None

    @property
    def quantity(self) -> Decimal:
        return sum((fill.quantity for fill in self.fills), ZERO)

    @property
    def gross(self) -> Decimal:
        return sum((fill.gross for fill in self.fills), ZERO)

    @property
    def fees(self) -> Decimal:
        return sum((fill.fee for fill in self.fills), ZERO)

    @property
    def state(self) -> str:
        if self.quantity == self.requested and self.quantity:
            return "filled"
        if self.fills or self.reason == "paper_no_executable_quantity":
            return "canceled"
        return "rejected"


class Wallet(RiskModel):
    opening: Decimal
    funded: Decimal
    free: Decimal
    high_water: Decimal
    reserved: Decimal = ZERO
    gross_realized: Decimal = ZERO
    gains: Decimal = ZERO
    losses: Decimal = ZERO
    fees: Decimal = ZERO

    @classmethod
    def open(cls, amount: Decimal) -> Wallet:
        return cls(opening=amount, funded=amount, free=amount, high_water=amount)

    def fund(self, target: Decimal) -> Wallet:
        delta = target - self.funded
        if self.free + delta < 0:
            raise ValueError("paper_funding_exceeds_free_cash")
        return self.model_copy(update={"funded": target, "free": self.free + delta})

    def buy(self, execution: Execution) -> Wallet:
        cost = execution.gross + execution.fees
        if cost > self.free:
            raise ValueError("paper_insufficient_cash")
        return self.model_copy(
            update={"free": self.free - cost, "fees": self.fees + execution.fees}
        )

    def sell(
        self, execution: Execution, gross_realized: Decimal, net: Decimal
    ) -> Wallet:
        return self.model_copy(
            update={
                "free": self.free + execution.gross - execution.fees,
                "gross_realized": self.gross_realized + gross_realized,
                "gains": self.gains + max(ZERO, net),
                "losses": self.losses - min(ZERO, net),
                "fees": self.fees + execution.fees,
            }
        )


class PaperPosition(RiskModel):
    opened_at: AwareDatetime
    symbol: str
    strategy: str
    setup: Decimal
    quantity: Decimal
    average_entry: Decimal
    gross_basis: Decimal
    basis: Decimal
    original_stop: Decimal
    original_target: Decimal
    stop: Decimal
    target: Decimal
    extended: bool = False
    exit_pending: str | None = None
    dust: str | None = None
    mark: Decimal | None = None
    mark_at: AwareDatetime | None = None
    exit_book_sequence: int | None = None
    checked_bid_sequence: int | None = None
    checked_candle_at: AwareDatetime | None = None
    trigger_bid: BidObservation | None = None
    health: str | None = None

    @classmethod
    def opened(
        cls,
        now: datetime,
        symbol: str,
        strategy: str,
        setup: Decimal,
        size: Sizing,
        fill: Execution,
    ) -> PaperPosition:
        with localcontext(RISK_CONTEXT):
            return cls(
                opened_at=now,
                symbol=symbol,
                strategy=strategy,
                setup=setup,
                quantity=fill.quantity,
                average_entry=fill.gross / fill.quantity,
                gross_basis=fill.gross,
                basis=fill.gross + fill.fees,
                original_stop=size.stop,
                original_target=size.target,
                stop=size.stop,
                target=size.target,
            )

    def sell(self, execution: Execution) -> tuple[PaperPosition, Decimal, Decimal]:
        with localcontext(RISK_CONTEXT):
            fraction = execution.quantity / self.quantity
            gross_basis = (self.gross_basis * fraction).quantize(
                MONEY_STEP, rounding=ROUND_FLOOR
            )
            basis = (self.basis * fraction).quantize(MONEY_STEP, rounding=ROUND_FLOOR)
            position = self.model_copy(
                update={
                    "quantity": self.quantity - execution.quantity,
                    "gross_basis": self.gross_basis - gross_basis,
                    "basis": self.basis - basis,
                }
            )
            return (
                position,
                execution.gross - gross_basis,
                execution.gross - execution.fees - basis,
            )


class BidObservation(RiskModel):
    sequence: int
    at: AwareDatetime
    bid: PositiveValue
    book: BookSnapshot | None = None

    @model_validator(mode="after")
    def validate_book(self) -> BidObservation:
        if self.book is not None and (
            self.book.bid != self.bid
            or self.book.sequence != self.sequence
            or self.book.observed_at != self.at
        ):
            raise ValueError("Paper bid observation does not match its book")
        return self


class ExitContext(RiskModel):
    candle_closed_at: AwareDatetime | None = None
    candle_close: Decimal | None = None
    bullish_trend: bool | None = None
    buying_pressure: bool | None = None
    market_normal: bool | None = None
    checked_candle_at: AwareDatetime | None = None
    setup_failure_at: AwareDatetime | None = None
    candle_history_checked: bool = False
    bids: tuple[BidObservation, ...] = ()


class ExitAction(RiskModel):
    reason: str
    position: PaperPosition
    execution: Execution | None = None
    missing: tuple[str, ...] = ()
    book: BookSnapshot | None = None
    failure: str | None = None


def _fill(
    quantity: Decimal, price: Decimal, fee_bps: Decimal, *, buy: bool
) -> PaperFill:
    gross = (price * quantity).quantize(
        MONEY_STEP, rounding=ROUND_CEILING if buy else ROUND_FLOOR
    )
    fee = (gross * fee_bps / BPS).quantize(MONEY_STEP, rounding=ROUND_CEILING)
    return PaperFill(quantity=quantity, price=price, gross=gross, fee=fee)


def _match(
    levels: tuple[tuple[Decimal, Decimal], ...],
    requested: Decimal,
    rules: SpotRules,
    fee_bps: Decimal,
    slippage_bps: Decimal,
    buy_limit: Decimal | None,
) -> Execution:
    buying = buy_limit is not None
    step = D(1).scaleb(-rules.base_precision)
    remaining = requested
    fills: list[PaperFill] = []
    failure = None
    for quote, available in levels:
        if buying:
            price = rules.price_ceil(quote * (1 + slippage_bps / BPS))
            if price > buy_limit:
                break
        else:
            price = rules.price_floor(quote * (1 - slippage_bps / BPS))
        if problem := rules.price_failure(price):
            failure = problem.code
            break
        quantity = (min(available, remaining) / step).to_integral_value(
            rounding=ROUND_FLOOR
        ) * step
        if quantity:
            fills.append(_fill(quantity, price, fee_bps, buy=buying))
            remaining -= quantity
        if not remaining:
            break
    return Execution(
        requested=requested,
        fills=tuple(fills),
        reason=(
            "paper_partial_fill_canceled"
            if fills and remaining
            else failure or "paper_no_executable_quantity"
            if remaining
            else None
        ),
    )


def match_buy(
    size: Sizing,
    book: BookSnapshot | None,
    rules: SpotRules | None,
    fee_bps: Decimal,
    slippage_bps: Decimal,
    now: datetime,
) -> Execution:
    cap = size.entry_limit
    if (
        cap is None
        or not rules
        or not rules.current(now)
        or not book
        or not book.fresh(now)
    ):
        return Execution(requested=size.quantity, reason="paper_execution_evidence")
    with localcontext(RISK_CONTEXT):
        return _match(book.asks, size.quantity, rules, fee_bps, slippage_bps, cap)


def sell_size(
    position: PaperPosition, bid: Decimal, rules: SpotRules, now: datetime
) -> tuple[Decimal | None, str | None]:
    if not rules.current(now) or rules.symbol != position.symbol:
        return None, "exchange_rules_unavailable"
    requested, failure = filter_size(
        rules, EntryIntent.MARKET_SELL, bid, position.quantity, now, 0, 0, None
    )
    return requested, failure.code if failure else None


def match_sell(
    quantity: Decimal,
    book: BookSnapshot,
    rules: SpotRules,
    fee_bps: Decimal,
    slippage_bps: Decimal,
) -> Execution:
    with localcontext(RISK_CONTEXT):
        return _match(book.bids, quantity, rules, fee_bps, slippage_bps, None)


def allocate_execution(
    execution: Execution, capacities: list[Decimal]
) -> list[list[tuple[int, PaperFill]]]:
    """Split fills in position order while conserving quantity, gross, and fee."""
    allocations: list[list[tuple[int, PaperFill]]] = [[] for _ in capacities]
    room = capacities.copy()
    position = 0
    with localcontext(RISK_CONTEXT):
        for index, fill in enumerate(execution.fills):
            quantity, gross, fee = fill.quantity, fill.gross, fill.fee
            while quantity:
                if position >= len(room):
                    raise ValueError("Paper fill exceeds the reconciled base balance")
                taken = min(quantity, room[position])
                fraction = taken / quantity
                allocated_gross = (gross * fraction).quantize(
                    MONEY_STEP, rounding=ROUND_FLOOR
                )
                allocated_fee = (fee * fraction).quantize(
                    MONEY_STEP, rounding=ROUND_FLOOR
                )
                allocations[position].append(
                    (
                        index,
                        PaperFill(
                            quantity=taken,
                            price=fill.price,
                            gross=allocated_gross,
                            fee=allocated_fee,
                        ),
                    )
                )
                room[position] -= taken
                quantity -= taken
                gross -= allocated_gross
                fee -= allocated_fee
                if not room[position]:
                    position += 1
    return allocations


def combined_residual(residuals: list[PaperPosition]) -> PaperPosition:
    with localcontext(RISK_CONTEXT):
        return residuals[0].model_copy(
            update={
                "quantity": sum((item.quantity for item in residuals), ZERO),
                "exit_book_sequence": None,
            }
        )


def _protected_stop(
    position: PaperPosition,
    rules: SpotRules,
    bid: Decimal,
    fee_bps: Decimal,
    slippage_bps: Decimal,
    profit: Decimal,
) -> Decimal | None:
    proceeds = position.basis + profit
    fee_factor = 1 - fee_bps / BPS
    slip_factor = 1 - slippage_bps / BPS
    if fee_factor <= 0 or slip_factor <= 0:
        return None
    normalized = rules.price_ceil(
        max(
            rules.price.minimum,
            (proceeds + MONEY_STEP) / position.quantity / fee_factor,
        )
    )
    stop = rules.price_ceil(normalized / slip_factor)
    modeled = _modeled_sell(position.quantity, stop, rules, fee_bps, slippage_bps)
    if (
        position.stop < stop < bid
        and rules.price_failure(stop) is None
        and modeled is not None
        and modeled >= proceeds
    ):
        return stop
    return None


def _modeled_sell(
    quantity: Decimal,
    bid: Decimal,
    rules: SpotRules,
    fee_bps: Decimal,
    slippage_bps: Decimal,
) -> Decimal | None:
    price = rules.price_floor(bid * (1 - slippage_bps / BPS))
    if rules.price_failure(price) is not None:
        return None
    fill = _fill(quantity, price, fee_bps, buy=False)
    return fill.gross - fill.fee


def _defensive_close(
    position: PaperPosition,
    context: ExitContext,
    now: datetime,
) -> datetime | None:
    if context.setup_failure_at is not None:
        if position.opened_at < context.setup_failure_at <= now:
            return context.setup_failure_at
    elif (
        not context.candle_history_checked
        and context.candle_closed_at is not None
        and position.opened_at < context.candle_closed_at <= now
        and context.candle_close is not None
        and context.candle_close < position.setup
    ):
        return context.candle_closed_at
    return None


def _latch_triggers(
    position: PaperPosition,
    context: ExitContext,
    captured_at: datetime,
    defensive_at: datetime | None,
    trigger_stop_from_bid: bool,
) -> PaperPosition:
    pending = position.exit_pending
    trigger_bid = position.trigger_bid
    checked = position.checked_bid_sequence
    for observation in context.bids:
        if position.dust or pending:
            break
        if (checked is not None and observation.sequence <= checked) or not (
            position.opened_at
            < observation.at
            <= captured_at
            < observation.at + BOOK_AGE
        ):
            continue
        if defensive_at is not None and observation.at >= defensive_at:
            break
        checked = observation.sequence
        if trigger_stop_from_bid and observation.bid <= position.stop:
            pending, trigger_bid = "paper_stop_loss", observation
            break
        if observation.bid >= position.target:
            pending, trigger_bid = "paper_take_profit", observation
            break
    if defensive_at is not None and pending is None and position.dust is None:
        pending = "paper_defensive_exit"
    return position.model_copy(
        update={
            "exit_pending": pending,
            "checked_bid_sequence": checked,
            "checked_candle_at": context.checked_candle_at
            or position.checked_candle_at,
            "trigger_bid": trigger_bid,
        }
    )


def evaluate_exit(
    position: PaperPosition,
    book: BookSnapshot | None,
    rules: SpotRules | None,
    context: ExitContext,
    now: datetime,
    *,
    fee_bps: Decimal,
    slippage_bps: Decimal,
    min_depth: Decimal,
    max_spread: Decimal,
    extensions: bool,
    captured_at: datetime | None = None,
    trigger_stop_from_bid: bool = True,
) -> ExitAction:
    previous = position
    defensive_at = _defensive_close(position, context, now)
    position = _latch_triggers(
        position, context, captured_at or now, defensive_at, trigger_stop_from_bid
    )
    if not book or not book.fresh(now):
        return ExitAction(reason="paper_exit_quote_unavailable", position=position)
    if position.mark_at and book.observed_at < position.mark_at:
        return ExitAction(reason="paper_waiting_for_book", position=position)
    if book.bid is not None:
        position = position.model_copy(
            update={"mark": book.bid, "mark_at": book.observed_at}
        )
    trigger_bid = position.trigger_bid
    new_trigger = trigger_bid if trigger_bid != previous.trigger_bid else None
    defensive_after = (
        defensive_at or position.checked_candle_at
        if position.exit_pending == "paper_defensive_exit"
        else None
    )
    if new_trigger and new_trigger.book is not None and new_trigger.book.fresh(now):
        book = new_trigger.book
    elif position.exit_pending and not position.dust:
        sequence_after = max(
            value if value is not None else -1
            for value in (
                previous.exit_book_sequence,
                previous.checked_bid_sequence,
                trigger_bid.sequence if trigger_bid else None,
            )
        )
        eligible = (
            frame.book
            for frame in context.bids
            if frame.book is not None
            and frame.book.fresh(now)
            and frame.sequence > sequence_after
            and (defensive_after is None or frame.at >= defensive_after)
        )
        book = next(eligible, book)
    if defensive_after is not None and book.observed_at < defensive_after:
        return ExitAction(reason="paper_exit_quote_unavailable", position=position)
    bid = book.bid
    if bid is None:
        return ExitAction(
            reason="paper_emergency_exit_unavailable",
            position=position.model_copy(
                update={"exit_pending": "paper_emergency_exit"}
            ),
        )
    severe = (book.bid_depth is not None and book.bid_depth < min_depth) or (
        book.spread_bps is not None and book.spread_bps >= 2 * max_spread
    )
    if position.dust is None and position.exit_pending is None:
        if trigger_stop_from_bid and bid <= position.stop:
            position = position.model_copy(update={"exit_pending": "paper_stop_loss"})
        elif bid >= position.target:
            position = position.model_copy(update={"exit_pending": "paper_take_profit"})
    if not rules or not rules.current(now) or rules.symbol != position.symbol:
        return ExitAction(
            reason="paper_emergency_exit_unavailable"
            if severe
            else "exchange_rules_unavailable",
            position=position.model_copy(
                update={"exit_pending": "paper_emergency_exit"}
            )
            if severe
            else position,
            failure="exchange_rules_unavailable",
        )
    with localcontext(RISK_CONTEXT):
        missing = ()
        if position.dust:
            trigger = "paper_residual_exit"
        elif trigger_stop_from_bid and bid <= position.stop:
            trigger = "paper_stop_loss"
        elif severe:
            trigger = "paper_emergency_exit"
        elif position.exit_pending and position.exit_pending != "paper_take_profit":
            trigger = position.exit_pending
        elif position.exit_pending == "paper_take_profit":
            trigger = "paper_take_profit"
            if (
                extensions
                and not position.extended
                and previous.exit_pending is None
                and bid >= position.target
                and (not new_trigger or new_trigger.book == book)
            ):
                fresh_candle = (
                    context.candle_closed_at is not None
                    and context.candle_closed_at
                    <= now
                    < context.candle_closed_at + ENTRY_INTERVAL
                )
                gates = {
                    "trend": context.bullish_trend,
                    "buying_pressure": context.buying_pressure
                    if fresh_candle
                    else None,
                    "market": context.market_normal,
                    "spread": book.spread_bps <= max_spread
                    if book.spread_bps is not None
                    else None,
                    "bid_depth": book.bid_depth >= min_depth
                    if book.bid_depth is not None
                    else None,
                    "ask_depth": book.ask_depth >= min_depth
                    if book.ask_depth is not None
                    else None,
                }
                missing = tuple(
                    key for key, value in gates.items() if value is not True
                )
                reward = position.original_target - position.average_entry
                proceeds = _modeled_sell(
                    position.quantity,
                    position.original_target,
                    rules,
                    fee_bps,
                    slippage_bps,
                )
                profit = proceeds - position.basis if proceeds is not None else ZERO
                stop = _protected_stop(
                    position, rules, bid, fee_bps, slippage_bps, profit / 2
                )
                target = rules.price_floor(position.original_target + reward / 2)
                sellable, _ = sell_size(position, bid, rules, now)
                protects = (
                    stop is not None
                    and profit > 0
                    and target > bid
                    and sellable == position.quantity
                )
                if not missing and protects and not rules.price_failure(target):
                    return ExitAction(
                        reason="paper_target_extended",
                        position=position.model_copy(
                            update={
                                "stop": stop,
                                "target": target,
                                "extended": True,
                                "exit_pending": None,
                                "trigger_bid": None,
                                "checked_candle_at": previous.checked_candle_at
                                if defensive_at is not None
                                else position.checked_candle_at,
                            }
                        ),
                    )
                if not protects or rules.price_failure(target):
                    missing = (*missing, "profit_protection")
        else:
            risk = position.average_entry - position.original_stop
            if bid >= position.average_entry + risk:
                stop = _protected_stop(
                    position, rules, bid, fee_bps, slippage_bps, ZERO
                )
                sellable, _ = sell_size(position, bid, rules, now)
                if stop is not None and sellable == position.quantity:
                    return ExitAction(
                        reason="paper_stop_tightened",
                        position=position.model_copy(update={"stop": stop}),
                    )
            return ExitAction(reason="paper_hold", position=position)

        position = position.model_copy(update={"exit_pending": trigger})
        requested, failure = sell_size(position, bid, rules, now)
        if failure in ("exchange_lot_size", "exchange_min_notional"):
            return ExitAction(
                reason="paper_emergency_exit_unavailable"
                if severe
                else "paper_residual",
                position=position.model_copy(update={"dust": failure}),
                missing=missing,
                failure=failure,
            )
        if requested is None:
            return ExitAction(
                reason=(
                    "paper_emergency_exit_unavailable"
                    if severe or trigger == "paper_emergency_exit"
                    else failure or "paper_sell_rejected"
                ),
                position=position,
                failure=failure,
            )
        if (
            position.exit_book_sequence is not None
            and book.sequence <= position.exit_book_sequence
        ):
            return ExitAction(reason="paper_waiting_for_book", position=position)
        execution = match_sell(requested, book, rules, fee_bps, slippage_bps)
        position = position.model_copy(update={"exit_book_sequence": book.sequence})
        return ExitAction(
            reason=trigger,
            position=position,
            execution=execution,
            missing=missing,
            book=book,
        )
