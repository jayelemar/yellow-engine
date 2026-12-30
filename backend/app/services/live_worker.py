"""Live order reconciliation and automatic position protection."""

from asyncio import gather, sleep, timeout
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext

import structlog
from app.core.market_constants import MARKET_SETTINGS
from app.models.schema import live_orders, live_trades
from app.services.binance_spot import (
    TERMINAL,
    SpotAccount,
    SpotClient,
    SpotMissing,
    SpotOrder,
    SpotRateLimited,
    SpotUnavailable,
)
from app.services.live_account import LiveSnapshot, record_live_event
from app.services.live_entries import submit_once
from app.services.live_ledger import (
    ExchangeEvidence,
    FillValue,
    LiveIntent,
    check_exchange_order,
    ledger_totals,
)
from app.services.live_market import LiveMarket, market_evidence
from app.services.live_store import (
    NANO,
    PositionState,
    Realization,
    active_trade,
    apply_order_readback,
    bound_scope,
    order_intent,
    pending_orders,
    recorded_orders,
    save_account_observation,
    save_trade,
    store_intent,
    utc_now,
    verified_stop,
)
from app.services.market_store import epoch_ms
from app.services.opportunity_store import ClosedWindows
from app.services.paper_execution import PaperPosition, evaluate_exit
from app.services.paper_store import check_exit_candles, position_context
from app.services.risk_engine import BPS, RISK_CONTEXT, ZERO, Policy, Regime
from app.services.risk_store import risk_status
from app.services.strategy_indicators import close_boundary
from app.services.trading import Environment, OperationMode
from app.services.trading_modes import TradingModeState, read_mode_state
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

LIVE_LOCK = 51731907
CANCEL_SETTLE_AFTER = timedelta(seconds=20)
ABSENCE_CHECK_AFTER = timedelta(seconds=30)
logger = structlog.get_logger(__name__)


async def inspect_order(client: SpotClient, row, asset: str) -> ExchangeEvidence:
    intent = order_intent(row)
    exchange_id = int(row.exchange_id) if row.exchange_id is not None else None
    prior = ExchangeEvidence.model_validate(row.evidence) if row.evidence else None
    if prior and row.status in TERMINAL:
        order = prior.order
        fills = tuple(item.fill for item in prior.fills)
    else:
        order = await client.order(row.symbol, row.client_id, exchange_id)
        fills = (
            await client.fills(row.symbol, order.exchange_id) if order.executed else ()
        )
        check_exchange_order(intent, order, fills, exchange_id=exchange_id)
    known = {entry.fill.exchange_id: entry for entry in prior.fills} if prior else {}
    values = []
    for fill in sorted(fills, key=lambda item: item.exchange_id):
        previous = known.get(fill.exchange_id)
        if previous is not None:
            if previous.fill != fill:
                raise SpotUnavailable("Exchange fill changed after reconciliation")
            values.append(previous)
            continue
        value = None if fill.fee and fill.fee_asset not in {asset, "USDT"} else ZERO
        values.append(FillValue(fill=fill, fee_value=value))
    return ExchangeEvidence(order=order, fills=tuple(values))


async def value_fees(
    database: AsyncEngine, client: SpotClient, uid: str, trade, orders
) -> None:
    assets = {
        item.fill.fee_asset
        for row in orders
        if row.evidence
        for item in ExchangeEvidence.model_validate(row.evidence).fills
        if item.fee_value is None
    }
    if not assets:
        return

    async def mark(asset: str) -> tuple[str, Decimal | None]:
        try:
            async with timeout(1):
                quote = await client.book(f"{asset}USDT")
            return asset, quote.ask
        except SpotRateLimited:
            raise
        except (SpotUnavailable, TimeoutError):
            return asset, None

    marks = dict(await gather(*(mark(asset) for asset in assets)))
    if not any(marks.values()):
        return
    async with database.begin() as db:
        await read_mode_state(db, for_write=True)
        await bound_scope(db, client.target, uid)
        for row in await recorded_orders(db, trade.id):
            if not row.evidence:
                continue
            evidence = ExchangeEvidence.model_validate(row.evidence)
            values = []
            with localcontext(RISK_CONTEXT):
                for item in evidence.fills:
                    rate = marks.get(item.fill.fee_asset)
                    values.append(
                        item.model_copy(
                            update={"fee_value": (item.fill.fee * rate).quantize(NANO)}
                        )
                        if item.fee_value is None and rate
                        else item
                    )
            if tuple(values) != evidence.fills:
                scope = await bound_scope(db, client.target, uid)
                await apply_order_readback(
                    db,
                    scope,
                    trade,
                    row,
                    evidence.model_copy(update={"fills": tuple(values)}),
                )


def project_position(trade, orders) -> PositionState:
    state = PositionState.model_validate(trade.state)
    entry = next(order for order in orders if order.role == "entry")
    buy = ExchangeEvidence.model_validate(entry.evidence) if entry.evidence else None
    if buy is None or not buy.fills:
        return (
            state.model_copy(update={"status": "unfilled", "protection": "none"})
            if entry.status in TERMINAL
            else state
        )
    entry_totals = ledger_totals(buy.fills, state.asset)
    sell_fills = tuple(
        fill
        for order in orders
        if order.role != "entry" and order.evidence
        for fill in ExchangeEvidence.model_validate(order.evidence).fills
    )
    if len(sell_fills) != len({item.fill.exchange_id for item in sell_fills}):
        raise SpotUnavailable("Spot sell fills are duplicated")
    sell = ledger_totals(sell_fills, state.asset)
    fee_pending = any(item.fee_value is None for item in (*buy.fills, *sell_fills))
    with localcontext(RISK_CONTEXT):
        available_for_fees = entry_totals.base - sell.quantity
        if entry_totals.base <= 0 or available_for_fees < 0:
            raise SpotUnavailable("Spot fill quantity could not be reconciled")
        # Confirmed sale quantities take precedence over base fees. The signed
        # account ledger separately debits any commission paid from other holdings.
        total_base_fee = -sell.base - sell.quantity
        quantity = available_for_fees - min(available_for_fees, total_base_fee)
        fraction = quantity / entry_totals.base
        gross = -entry_totals.gross
        cost = -entry_totals.cash + entry_totals.external_fees
        remaining = (cost * fraction).quantize(NANO)
        position = state.position or PaperPosition(
            opened_at=datetime.fromtimestamp(
                min(item.fill.executed_ms for item in buy.fills) / 1000, UTC
            ),
            symbol=entry.symbol,
            strategy=state.strategy,
            setup=state.setup,
            quantity=quantity,
            average_entry=gross / entry_totals.quantity,
            gross_basis=gross,
            basis=cost,
            original_stop=state.sizing.stop,
            original_target=state.sizing.target,
            stop=state.sizing.stop,
            target=state.sizing.target,
        )
        position = position.model_copy(
            update={
                "quantity": quantity,
                "average_entry": gross / entry_totals.quantity,
                "gross_basis": (gross * fraction).quantize(NANO),
                "basis": remaining,
            }
        )
        realizations = []
        running_base = entry_totals.base
        running_basis = cost
        for observation in sorted(
            sell_fills, key=lambda item: (item.fill.executed_ms, item.fill.exchange_id)
        ):
            part = ledger_totals((observation,), state.asset)
            running_base -= part.quantity
            external_fee = part.external_fees
            fill = observation.fill
            if fill.fee_asset == state.asset:
                charged_to_position = min(available_for_fees, fill.fee)
                available_for_fees -= charged_to_position
                running_base -= charged_to_position
                external_fee += (fill.fee - charged_to_position) * fill.price
            remainder = (cost * running_base / entry_totals.base).quantize(NANO)
            net = part.cash - external_fee - (running_basis - remainder)
            running_basis = remainder
            realizations.append(
                Realization(
                    occurred_at=datetime.fromtimestamp(
                        observation.fill.executed_ms / 1000, UTC
                    ),
                    net=net.quantize(NANO),
                )
            )
    exit_finished = quantity == 0 and all(order.status in TERMINAL for order in orders)
    return state.model_copy(
        update={
            "status": (
                ("settling" if fee_pending else "closed")
                if exit_finished
                else ("entering" if entry.status not in TERMINAL else "open")
            ),
            "protection": "none" if exit_finished else state.protection,
            "position": position,
            "realized": sum((entry.net for entry in realizations), ZERO),
            "proceeds": sell.cash,
            "realizations": () if fee_pending else tuple(realizations),
            "fee_pending": fee_pending,
        }
    )


async def save_alert(
    db: AsyncConnection, trade, state: PositionState, alert: str
) -> None:
    await save_trade(
        db,
        trade.id,
        state.model_copy(update={"alert": alert, "protection": "unverified"}),
    )
    if state.alert != alert:
        await record_live_event(
            db,
            "live_protection",
            "blocked",
            str(trade.id),
            {"symbol": trade.symbol, "reason": alert},
        )


async def position_policy(
    db: AsyncConnection,
    trade,
    state: PositionState,
    mode: TradingModeState,
    market: LiveMarket,
    windows: ClosedWindows,
    now: datetime,
    fee_bps: Decimal,
) -> tuple[PositionState, Policy]:
    assert state.position is not None
    full = state.position
    if full.dust is not None or full.exit_book_sequence is not None:
        full = full.model_copy(update={"dust": None, "exit_book_sequence": None})
    if full.exit_pending == "paper_stop_loss":
        full = full.model_copy(update={"exit_pending": None, "trigger_bid": None})
    status = await risk_status(db, mode, now)
    policy = status.policy
    cutoff = close_boundary(epoch_ms(now), "15m")
    context = position_context(
        (await windows.read(db, [trade.instrument_id], cutoff)).get(
            trade.instrument_id, {}
        ),
        now,
        status.market.complete
        and status.market.current(now)
        and status.market.state == Regime.NORMAL,
    )
    checked, failed = await check_exit_candles(db, trade.instrument_id, full, cutoff)
    context = context.model_copy(
        update={
            "checked_candle_at": checked,
            "setup_failure_at": failed,
            "candle_history_checked": True,
        }
    )
    sellable = market.protection_grid(full.quantity)
    # Attribute the whole remaining cost to the sellable units when deciding
    # how much profit the replacement stop needs to protect.
    actionable_position = (
        full.model_copy(update={"quantity": sellable}) if sellable > 0 else full
    )
    result = evaluate_exit(
        actionable_position,
        market.book,
        market.rules,
        context,
        now,
        fee_bps=fee_bps,
        slippage_bps=policy.slippage_bps,
        min_depth=MARKET_SETTINGS.min_depth,
        max_spread=MARKET_SETTINGS.max_spread_bps,
        extensions=not state.fee_pending,
        trigger_stop_from_bid=False,
    )
    # Live tracks exit attempts and residual quantities through exchange orders.
    position = result.position.model_copy(
        update={"quantity": full.quantity, "dust": None, "exit_book_sequence": None}
    )
    next_action, next_stop, next_target = (
        state.next_action,
        state.next_stop,
        state.next_target,
    )
    if result.reason in {"paper_stop_tightened", "paper_target_extended"}:
        next_action = (
            "extend" if result.reason == "paper_target_extended" else "tighten"
        )
        next_stop, next_target = position.stop, position.target
        position = position.model_copy(
            update={
                "stop": state.position.stop,
                "target": state.position.target,
                "extended": state.position.extended,
            }
        )
    elif result.reason in {
        "paper_take_profit",
        "paper_defensive_exit",
        "paper_emergency_exit",
    }:
        next_action = (
            "target" if position.exit_pending == "paper_take_profit" else "defensive"
        )
    return state.model_copy(
        update={
            "position": position,
            "next_action": next_action,
            "next_stop": next_stop,
            "next_target": next_target,
        }
    ), policy


async def external_order_affects_position(
    client: SpotClient, orders, open_orders: tuple[SpotOrder, ...], market: LiveMarket
) -> bool:
    owned = {row.client_id for row in pending_orders(orders)}
    symbols = {order.symbol for order in open_orders if order.client_id not in owned}
    if market.rules.symbol in symbols:
        return True
    assets = await gather(*(client.symbol_assets(symbol) for symbol in sorted(symbols)))
    return any(market.asset in pair for pair in assets)


async def manage_position(
    db: AsyncConnection,
    scope,
    mode: TradingModeState,
    trade,
    orders,
    account: SpotAccount,
    open_orders: tuple[SpotOrder, ...],
    market: LiveMarket,
    windows: ClosedWindows,
    now: datetime,
    fee_bps: Decimal,
    external_asset_order: bool,
) -> tuple[LiveIntent | None, int | None]:
    state = project_position(trade, orders)
    if state.status in ("closed", "unfilled"):
        await save_trade(db, trade.id, state)
        await record_live_event(
            db,
            "live_trade_settled",
            state.status,
            str(trade.id),
            {"symbol": trade.symbol},
        )
        return None, None
    if state.status == "settling":
        await save_trade(
            db,
            trade.id,
            state.model_copy(
                update={
                    "alert": "live_fee_valuation_unavailable",
                    "protection": "none",
                }
            ),
        )
        return None, None
    pending = pending_orders(orders)
    if state.position is None or any(
        order.role == "exit" or (order.role == "stop" and order.status != "NEW")
        for order in pending
    ):
        await save_alert(db, trade, state, "live_order_unresolved")
        return None, None
    if (
        mode.environment != Environment.LIVE
        or mode.operation_mode != OperationMode.MANUAL
    ):
        await save_alert(db, trade, state, "live_manual_required")
        return None, None
    position = state.position
    snapshot = LiveSnapshot.model_validate(scope.snapshot)
    base = account.balance(state.asset)
    expected = snapshot.expected_assets.get(state.asset)
    if (
        market.asset != state.asset
        or base.total != expected
        or base.total < position.quantity
        or not account.can_trade
        or external_asset_order
    ):
        await save_alert(db, trade, state, "live_exposure_unreconciled")
        return None, None
    stop = verified_stop(orders)
    entering = state.status == "entering"
    if state.cancel_id is not None:
        if stop is None or stop.client_id != state.cancel_id:
            state = state.model_copy(update={"cancel_id": None})
        elif (
            state.cancel_attempted_at is None
            or now < state.cancel_attempted_at + CANCEL_SETTLE_AFTER
        ):
            await save_trade(db, trade.id, state)
            return None, None
        else:
            state = state.model_copy(
                update={
                    "cancel_id": None,
                    "cancel_attempted_at": None,
                    "next_action": None,
                    "next_stop": None,
                    "next_target": None,
                    "exit_floor": None,
                }
            )
            await save_trade(db, trade.id, state)
            return None, None
    if (
        stop is not None
        and state.next_stop == stop.price
        and state.next_action in {"tighten", "extend", "restore"}
        and stop.quantity >= market.protection_grid(position.quantity) > 0
    ):
        change = state.next_action
        extended = change == "extend"
        position = position.model_copy(
            update={
                "stop": stop.price,
                "target": state.next_target,
                "extended": position.extended or extended,
            }
        )
        state = state.model_copy(
            update={
                "position": position,
                "next_action": None,
                "next_stop": None,
                "next_target": None,
                "cancel_attempted_at": None,
            }
        )
        await record_live_event(
            db,
            {
                "extend": "live_target_extended",
                "tighten": "live_stop_tightened",
                "restore": "live_stop_restored",
            }[change],
            "verified",
            str(trade.id),
            {"symbol": trade.symbol, "stop": str(position.stop)},
        )
    assert market.book.bid is not None
    if stop is not None:
        if stop.quantity > position.quantity or stop.price != position.stop:
            await save_alert(db, trade, state, "live_stop_mismatch")
            return None, None
        before = state
        covered = stop.quantity >= market.protection_grid(position.quantity) > 0
        state = state.model_copy(
            update={
                "protection": "verified" if covered else "partial",
                "alert": "live_fee_valuation_unavailable"
                if state.fee_pending
                else None,
            }
        )
        if not covered:
            state = state.model_copy(
                update={
                    "alert": "live_stop_undercovered",
                    "next_action": "restore",
                    "next_stop": position.stop,
                    "next_target": position.target,
                }
            )
        if entering:
            await save_trade(db, trade.id, state)
            return None, None
        policy = None
        if state.next_action is None:
            state, policy = await position_policy(
                db, trade, state, mode, market, windows, now, fee_bps
            )
        await save_trade(db, trade.id, state)
        if covered and before.protection != "verified":
            await record_live_event(
                db,
                "live_stop_verified",
                "success",
                str(trade.id),
                {"symbol": trade.symbol},
            )
        if state.next_action and market.book.fresh(now):
            limit = None
            other_orders = tuple(
                order for order in open_orders if order.client_id != stop.client_id
            )
            if state.next_action in {"tighten", "extend", "restore"}:
                assert state.next_stop is not None
                quantity = market.stop_quantity(
                    position.quantity, state.next_stop, now, orders=other_orders
                )
                if quantity is not None and quantity < stop.quantity:
                    quantity = None
                if quantity is None and state.next_action == "extend":
                    state = state.model_copy(
                        update={
                            "next_action": "target",
                            "next_stop": None,
                            "next_target": None,
                        }
                    )
                    policy = policy or (await risk_status(db, mode, now)).policy
                    limit = market.rules.price_floor(
                        market.book.bid * (1 - policy.slippage_bps / BPS)
                    )
                    quantity, _ = market.sellable(
                        position.quantity, now, limit=limit, orders=other_orders
                    )
            elif state.next_action == "target":
                policy = policy or (await risk_status(db, mode, now)).policy
                limit = market.rules.price_floor(
                    market.book.bid * (1 - policy.slippage_bps / BPS)
                )
                quantity, _ = market.sellable(
                    position.quantity, now, limit=limit, orders=other_orders
                )
            else:
                quantity, _ = market.sellable(
                    position.quantity, now, orders=other_orders
                )
            if quantity is not None:
                await save_trade(
                    db,
                    trade.id,
                    state.model_copy(
                        update={
                            "protection": "cancel_pending",
                            "cancel_id": stop.client_id,
                            "cancel_attempted_at": now,
                            "exit_floor": limit,
                        }
                    ),
                )
                await record_live_event(
                    db,
                    "live_stop_cancel_requested",
                    "pending",
                    stop.client_id,
                    {"symbol": trade.symbol, "reason": state.next_action},
                )
                return None, int(stop.exchange_id)
            await save_trade(
                db,
                trade.id,
                state.model_copy(
                    update={
                        "next_action": None,
                        "next_stop": None,
                        "next_target": None,
                        "exit_floor": None,
                        "cancel_attempted_at": None,
                    }
                ),
            )
        return None, None
    quantity, failure = market.sellable(
        min(position.quantity, base.free), now, orders=open_orders
    )
    if quantity is None:
        completed_sale = any(
            row.role != "entry"
            and row.evidence
            and ExchangeEvidence.model_validate(row.evidence).order.executed
            for row in orders
        )
        if (
            completed_sale
            and not state.fee_pending
            and not entering
            and base.free >= position.quantity
            and failure in {"exchange_lot_size", "exchange_min_notional"}
        ):
            state = state.model_copy(
                update={
                    "status": "residual",
                    "protection": "none",
                    "position": position.model_copy(
                        update={
                            "dust": failure,
                            "mark": market.book.bid,
                            "mark_at": now,
                        }
                    ),
                    "alert": failure,
                }
            )
            await save_trade(db, trade.id, state)
            await record_live_event(
                db,
                "live_residual",
                "retained",
                str(trade.id),
                {
                    "symbol": trade.symbol,
                    "quantity": str(position.quantity),
                    "reason": failure,
                },
            )
        else:
            await save_alert(db, trade, state, failure or "live_exposure_unreconciled")
        return None, None
    breach = market.last_price <= position.stop and not entering
    actionable = "stop_breach" if breach else state.next_action
    if actionable in {"target", "defensive", "stop_breach"}:
        previous = next(
            (
                row
                for row in reversed(orders)
                if row.role == "exit"
                and (row.price is not None) == (actionable == "target")
                and (
                    actionable != "stop_breach"
                    or (
                        state.exit_attempt_reason == "stop_breach"
                        and row.client_id == state.exit_attempt_id
                    )
                )
                and (
                    state.cancel_attempted_at is None
                    or row.created_at >= state.cancel_attempted_at
                )
            ),
            None,
        )
        if (
            previous
            and previous.evidence
            and previous.status in TERMINAL
            and not (ExchangeEvidence.model_validate(previous.evidence).order.executed)
        ):
            actionable = None
        elif previous is not None and previous.status in {
            "REJECTED",
            "RETRYABLE_REJECT",
            "ABSENT",
        }:
            actionable = None
        if breach and actionable is None:
            await save_alert(db, trade, state, "live_protection_unavailable")
            return None, None
    if actionable in {"target", "defensive", "stop_breach"}:
        limit = None
        if actionable == "target":
            limit = state.exit_floor
            limit_size, _ = (
                market.sellable(
                    min(position.quantity, base.free),
                    now,
                    limit=limit,
                    orders=open_orders,
                )
                if limit is not None and market.book.bid >= limit
                else (None, None)
            )
            if limit_size is None:
                actionable = None
            else:
                quantity = limit_size
        if actionable is not None:
            intent = await store_intent(
                db, scope, trade.id, trade.symbol, "exit", quantity, limit
            )
            await save_trade(
                db,
                trade.id,
                state.model_copy(
                    update={
                        "protection": "pending",
                        "exit_attempt_id": intent.client_id,
                        "exit_attempt_reason": actionable,
                    }
                ),
            )
            return intent, None
    replacement = (
        state.next_stop if actionable in {"extend", "tighten", "restore"} else None
    )

    def eligible_stop(price: Decimal) -> Decimal | None:
        history = [
            row
            for row in orders
            if row.role == "stop" and row.price == price and row.status != "UNSENT"
        ]
        last = history[-1] if history else None
        if last and last.status == "REJECTED":
            return None
        if last and last.status in {"RETRYABLE_REJECT", "ABSENT"}:
            failures = 0
            for attempt in reversed(history):
                if attempt.evidence:
                    break
                failures += attempt.status in {"RETRYABLE_REJECT", "ABSENT"}
            if now < last.created_at + timedelta(seconds=5) or failures > 1:
                return None
        return market.stop_quantity(
            min(position.quantity, base.free), price, now, orders=open_orders
        )

    price = replacement or position.stop
    protection_size = eligible_stop(price)
    if protection_size is None and price != position.stop:
        price = position.stop
        actionable = None
        protection_size = eligible_stop(price)
    if protection_size is None:
        await save_alert(db, trade, state, "live_protection_unavailable")
        return None, None
    if actionable is None:
        state = state.model_copy(
            update={
                "next_action": None,
                "next_stop": None,
                "next_target": None,
                "exit_floor": None,
                "cancel_attempted_at": None,
                "position": position.model_copy(update={"exit_pending": None}),
            }
        )
    intent = await store_intent(
        db, scope, trade.id, trade.symbol, "stop", protection_size, price
    )
    await save_trade(
        db,
        trade.id,
        state.model_copy(
            update={
                "protection": "pending",
                "exit_attempt_id": None,
                "exit_attempt_reason": None,
            }
        ),
    )
    return intent, None


async def live_cycle(
    database: AsyncEngine, client: SpotClient, windows: ClosedWindows
) -> None:
    await client.verify_permissions()
    account, open_orders = await gather(client.account(), client.open_orders())
    uid = str(account.uid)
    async with database.begin() as db:
        # The mode lock serializes worker snapshots with entry and mode writes.
        await read_mode_state(db, for_write=True)
        await save_account_observation(
            db, client.target, account, open_orders, utc_now()
        )
        trade = await active_trade(db)
        if trade is not None:
            orders = await recorded_orders(db, trade.id)
            state = PositionState.model_validate(trade.state)
    if trade is None:
        await refresh_residual(database, client, account)
        return
    current = pending_orders(orders)
    changed = False
    for order in current:
        try:
            evidence = await inspect_order(client, order, state.asset)
        except SpotUnavailable as error:
            if isinstance(error, SpotMissing) and await confirm_intent_absent(
                database, client, uid, order, state.asset
            ):
                changed = True
                continue
            async with database.begin() as db:
                await read_mode_state(db, for_write=True)
                await bound_scope(db, client.target, uid)
                current_trade = await active_trade(db)
                if current_trade is not None and current_trade.id == trade.id:
                    await save_alert(
                        db,
                        current_trade,
                        PositionState.model_validate(current_trade.state),
                        "live_order_unresolved",
                    )
            if isinstance(error, SpotRateLimited):
                raise
            return
        async with database.begin() as db:
            await read_mode_state(db, for_write=True)
            scope = await bound_scope(db, client.target, uid)
            current_trade = await active_trade(db)
            if current_trade is None or current_trade.id != trade.id:
                return
            record = (
                await db.execute(
                    select(live_orders).where(
                        live_orders.c.client_id == order.client_id
                    )
                )
            ).one()
            if record.status == "REJECTED":
                raise SpotUnavailable("Rejected order later appeared on the exchange")
            changed |= record.status != evidence.order.status or (
                bool(evidence.fills)
                and record.evidence != evidence.model_dump(mode="json", by_alias=True)
            )
            await apply_order_readback(db, scope, current_trade, record, evidence)
    if changed:
        account, open_orders = await gather(client.account(), client.open_orders())
        if str(account.uid) != uid:
            raise SpotUnavailable("Spot account changed")
    try:
        market = await market_evidence(client, trade.symbol)
        external_asset_order = await external_order_affects_position(
            client, orders, open_orders, market
        )
    except SpotUnavailable:
        async with database.begin() as db:
            await read_mode_state(db, for_write=True)
            await bound_scope(db, client.target, uid)
            current_trade = await active_trade(db)
            if current_trade is None or current_trade.id != trade.id:
                return
            trade = current_trade
            state = PositionState.model_validate(trade.state)
            orders = await recorded_orders(db, trade.id)
            latest = project_position(trade, orders)
            await save_account_observation(
                db,
                client.target,
                account,
                open_orders,
                utc_now(),
                projected=latest,
            )
            if latest.status in {"closed", "unfilled"}:
                await save_trade(db, trade.id, latest)
                await record_live_event(
                    db,
                    "live_trade_settled",
                    latest.status,
                    str(trade.id),
                    {"symbol": trade.symbol},
                )
            elif (
                verified_stop(orders) is None
                or state.protection != "verified"
                or (
                    latest.position is not None
                    and (
                        state.position is None
                        or latest.position.quantity > state.position.quantity
                    )
                )
            ):
                await save_alert(db, trade, latest, "live_protection_unavailable")
            else:
                await save_trade(db, trade.id, latest)
        raise
    fee_bps = (
        state.sizing.target_fee
        / (state.sizing.quantity * state.sizing.target_fill)
        * BPS
    )
    now = utc_now()
    async with database.begin() as db:
        mode = await read_mode_state(db, for_write=True)
        await bound_scope(db, client.target, uid)
        current_trade = await active_trade(db)
        if current_trade is None or current_trade.id != trade.id:
            return
        orders = await recorded_orders(db, trade.id)
        projected = project_position(current_trade, orders)
        if projected.position is not None:
            projected = projected.model_copy(
                update={
                    "position": projected.position.model_copy(
                        update={
                            "mark": market.book.bid,
                            "mark_at": market.book.observed_at,
                        }
                    ),
                }
            )
        await save_account_observation(
            db,
            client.target,
            account,
            open_orders,
            now,
            projected=projected,
        )
        scope = await bound_scope(db, client.target, uid)
        intent, cancel = await manage_position(
            db,
            scope,
            mode,
            current_trade,
            orders,
            account,
            open_orders,
            market,
            windows,
            now,
            fee_bps,
            external_asset_order,
        )
    if intent is not None:
        await submit_once(database, client, uid, intent, now + timedelta(seconds=3))
    elif cancel is not None and utc_now() < now + timedelta(seconds=3):
        try:
            await client.cancel(trade.symbol, cancel)
        except SpotUnavailable:
            logger.warning("live_stop_cancel_needs_readback")
    elif cancel is None and projected.fee_pending:
        await value_fees(database, client, uid, trade, orders)


async def confirm_intent_absent(
    database: AsyncEngine, client: SpotClient, uid: str, order, asset: str
) -> bool:
    now = utc_now()
    started = order.created_at - timedelta(seconds=5)
    if (
        order.status != "SUBMITTED"
        or order.evidence
        or order.exchange_id
        or now < order.created_at + ABSENCE_CHECK_AFTER
        or now - started >= timedelta(hours=24)
    ):
        return False
    account, open_orders, activity = await gather(
        client.account(),
        client.open_orders(),
        client.order_activity(order.symbol, started, now),
    )
    history, fills = activity
    if str(account.uid) != uid or any(
        item.symbol == order.symbol for item in open_orders
    ):
        return False
    async with database.begin() as db:
        await read_mode_state(db, for_write=True)
        row = await bound_scope(db, client.target, uid)
        known = {
            int(item.exchange_id)
            for item in await recorded_orders(db, order.trade_id)
            if item.exchange_id is not None
        }
        if any(item.exchange_id not in known for item in history) or any(
            item.order_id not in known for item in fills
        ):
            return False
        snapshot = LiveSnapshot.model_validate(row.snapshot)
        if account.balance("USDT").total != snapshot.expected_usdt or account.balance(
            asset
        ).total != snapshot.expected_assets.get(asset):
            return False
        change = await db.execute(
            live_orders.update()
            .where(
                live_orders.c.client_id == order.client_id,
                live_orders.c.status == "SUBMITTED",
                live_orders.c.exchange_id.is_(None),
            )
            .values(status="ABSENT")
        )
        if not change.rowcount:
            return False
        await record_live_event(
            db,
            "live_order_reconciled",
            "absent",
            order.client_id,
            {"symbol": order.symbol, "role": order.role},
        )
    return True


async def refresh_residual(
    database: AsyncEngine, client: SpotClient, account: SpotAccount
) -> None:
    now = utc_now()
    uid = str(account.uid)
    async with database.begin() as db:
        await bound_scope(db, client.target, uid)
        candidate = (
            await db.execute(
                select(live_trades)
                .where(live_trades.c.state["status"].astext == "residual")
                .order_by(
                    live_trades.c.state["residual_checked_at"]
                    .astext.asc()
                    .nulls_first()
                )
                .limit(1)
            )
        ).one_or_none()
    if candidate is None:
        return
    state = PositionState.model_validate(candidate.state)
    if state.position is None or (
        state.residual_checked_at
        and now < state.residual_checked_at + timedelta(minutes=1)
    ):
        return
    try:
        market = await market_evidence(client, candidate.symbol)
    except SpotRateLimited:
        raise
    except SpotUnavailable:
        market = None
    async with database.begin() as db:
        await read_mode_state(db, for_write=True)
        now = utc_now()
        scope = await bound_scope(db, client.target, uid)
        previous_state = await db.scalar(
            select(live_trades.c.state).where(live_trades.c.id == candidate.id)
        )
        if previous_state != candidate.state or await active_trade(db) is not None:
            return
        snapshot = LiveSnapshot.model_validate(scope.snapshot)
        balance = account.balance(state.asset)
        if balance.total != snapshot.expected_assets.get(state.asset):
            reason = "live_exposure_unreconciled"
        elif market is None:
            reason = "exchange_rules_unavailable"
        else:
            sellable, failure = market.sellable(
                min(balance.free, state.position.quantity), now
            )
            reason = "live_residual_executable" if sellable else failure
        position = state.position.model_copy(
            update={
                "dust": reason,
                "mark": market.book.bid if market else None,
                "mark_at": market.book.observed_at if market else None,
            }
        )
        state = state.model_copy(
            update={
                "position": position,
                "alert": reason,
                "residual_checked_at": now,
            }
        )
        await db.execute(
            live_trades.update()
            .where(live_trades.c.id == candidate.id)
            .values(state=state.model_dump(mode="json"))
        )


async def run_live_worker(database: AsyncEngine, client: SpotClient) -> None:
    windows = ClosedWindows()
    async with client:
        while True:
            try:
                async with database.connect() as leader:
                    acquired = await leader.scalar(
                        text("SELECT pg_try_advisory_lock(:key)"), {"key": LIVE_LOCK}
                    )
                    await leader.commit()
                    if acquired:
                        try:
                            while True:
                                try:
                                    await live_cycle(database, client, windows)
                                except SpotRateLimited as error:
                                    logger.warning(
                                        "live_rate_limited", retry_seconds=error.seconds
                                    )
                                    await sleep(error.seconds)
                                except (SpotUnavailable, ValueError, ArithmeticError):
                                    logger.warning("live_reconciliation_unavailable")
                                    await sleep(5)
                                await sleep(2)
                                await leader.execute(text("SELECT 1"))
                                await leader.commit()
                        finally:
                            try:
                                await leader.execute(
                                    text("SELECT pg_advisory_unlock(:key)"),
                                    {"key": LIVE_LOCK},
                                )
                                await leader.commit()
                            except SQLAlchemyError:
                                await leader.invalidate()
            except (OSError, SQLAlchemyError):
                logger.warning("live_database_unavailable")
            await sleep(3)
