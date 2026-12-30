"""Durable state and transaction boundaries for Live Manual."""

from datetime import UTC, datetime
from decimal import Decimal, localcontext
from typing import Literal
from uuid import UUID, uuid4

from app.models.schema import live_account, live_orders, live_proposals, live_trades
from app.services.binance_spot import (
    ACTIVE,
    TERMINAL,
    SpotAccount,
    SpotOrder,
    SpotUnavailable,
)
from app.services.live_account import (
    ACCOUNT_MAX_AGE,
    LiveSnapshot,
    binding,
    record_live_event,
    set_live_scope,
)
from app.services.live_ledger import ExchangeEvidence, LiveIntent, Role, ledger_totals
from app.services.paper_execution import PaperPosition
from app.services.paper_store import ApprovalTerms, Candidate
from app.services.risk_engine import RISK_CONTEXT, ZERO, RiskModel, Sizing
from app.services.trading import Environment
from app.services.trading_modes import Reconciliation, TradingModeState, reconcile_local
from pydantic import AwareDatetime
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

IN_FLIGHT = ("SUBMITTED", "NEW", "PARTIALLY_FILLED", "PENDING_CANCEL", "PENDING_NEW")
NANO = Decimal("1e-18")


def utc_now() -> datetime:
    return datetime.now(UTC)


class Offer(RiskModel):
    signal_id: str
    symbol: str
    strategy: str
    target: Literal["production", "testnet"]
    revision: UUID
    mode_revision: AwareDatetime
    expires_at: AwareDatetime
    terms: ApprovalTerms
    sizing: Sizing


class Realization(RiskModel):
    occurred_at: AwareDatetime
    net: Decimal


class PositionState(RiskModel):
    status: Literal[
        "rejected", "entering", "open", "closed", "unfilled", "residual", "settling"
    ]
    asset: str
    sizing: Sizing
    setup: Decimal
    strategy: str
    position: PaperPosition | None = None
    protection: str = "pending"
    alert: str | None = None
    next_action: str | None = None
    next_stop: Decimal | None = None
    next_target: Decimal | None = None
    exit_floor: Decimal | None = None
    cancel_id: str | None = None
    cancel_attempted_at: AwareDatetime | None = None
    fee_pending: bool = False
    exit_attempt_id: str | None = None
    exit_attempt_reason: str | None = None
    residual_checked_at: AwareDatetime | None = None
    realized: Decimal = ZERO
    proceeds: Decimal = ZERO
    realizations: tuple[Realization, ...] = ()


async def bound_scope(db: AsyncConnection, target: str, account: str | None = None):
    row = await binding(db)
    if (
        row is None
        or row.target != target
        or (account is not None and row.account != account)
    ):
        raise SpotUnavailable("Spot account binding could not be verified")
    await set_live_scope(db, row.target, row.account)
    return row


async def active_trade(db: AsyncConnection):
    return (
        await db.execute(select(live_trades).where(live_trades.c.active))
    ).one_or_none()


async def recorded_orders(db: AsyncConnection, trade_id: UUID):
    return (
        await db.execute(
            select(live_orders)
            .where(live_orders.c.trade_id == trade_id)
            .order_by(live_orders.c.created_at, live_orders.c.client_id)
        )
    ).all()


async def mode_evidence(db: AsyncConnection, target: str, environment: Environment):
    local = await reconcile_local(db, environment)
    if environment != Environment.LIVE:
        return local
    row = await binding(db)
    if row is None and target == "disabled":
        return local
    now = utc_now()
    if (
        row is None
        or target != row.target
        or not (row.checked_at <= now < row.checked_at + ACCOUNT_MAX_AGE)
    ):
        return Reconciliation(resolved=False)
    await set_live_scope(db, row.target, row.account)
    snapshot = LiveSnapshot.model_validate(row.snapshot)
    trade = await active_trade(db)
    return Reconciliation(
        open_positions=local.open_positions
        or bool(trade)
        or snapshot.open_positions > 0,
        pending_orders=local.pending_orders or snapshot.open_orders > 0,
        resolved=local.resolved and not snapshot.unresolved and snapshot.reason is None,
    )


async def save_account_observation(
    db: AsyncConnection,
    target: str,
    account: SpotAccount,
    open_orders: tuple[SpotOrder, ...],
    observed_at: datetime,
    *,
    projected: PositionState | None = None,
) -> LiveSnapshot:
    uid = str(account.uid)
    row = await binding(db)
    if row is not None and (row.target, row.account) != (target, uid):
        raise SpotUnavailable("Spot account does not match the database binding")
    await set_live_scope(db, target, uid)
    usdt = account.balance("USDT")
    if row is None:
        snapshot = LiveSnapshot(
            free_usdt=usdt.free,
            locked_usdt=usdt.locked,
            expected_usdt=usdt.total,
            open_orders=len(open_orders),
            reason="live_account_orders_present" if open_orders else None,
        )
        await db.execute(
            live_account.insert().values(
                target=target,
                account=uid,
                starting_usdt=usdt.total,
                high_water_usdt=usdt.total,
                snapshot=snapshot.model_dump(mode="json"),
                checked_at=observed_at,
            )
        )
        await record_live_event(db, "live_account_bound", "success", target, {})
        return snapshot
    prior = LiveSnapshot.model_validate(row.snapshot)
    trade = await active_trade(db)
    in_flight = await recorded_orders(db, trade.id) if trade else []
    own_orders = {order.client_id for order in in_flight if order.status in IN_FLIGHT}
    unexpected = tuple(
        sorted(
            {order.symbol for order in open_orders if order.client_id not in own_orders}
        )
    )
    uncertain = any(order.status == "SUBMITTED" for order in in_flight)
    discrepancy = usdt.total != prior.expected_usdt or any(
        account.balance(asset).total != quantity
        for asset, quantity in prior.expected_assets.items()
    )
    reason = None
    if not account.can_trade:
        reason = "live_account_trading_unavailable"
    elif unexpected:
        reason = "live_external_orders"
    elif discrepancy:
        reason = "live_balances_unreconciled"
    elif uncertain:
        reason = "live_order_unresolved"
    elif trade is not None and projected is None:
        reason = "live_position_refreshing"
    state = projected or (PositionState.model_validate(trade.state) if trade else None)
    position = state.position if state else None
    value = ZERO
    mark_at = None
    if projected is not None and position is not None and position.quantity > 0:
        if (
            position.mark is not None
            and position.mark_at is not None
            and position.mark_at <= observed_at < position.mark_at + ACCOUNT_MAX_AGE
        ):
            mark_at = position.mark_at
            with localcontext(RISK_CONTEXT):
                value = (position.mark * position.quantity).quantize(NANO)
        elif reason is None:
            reason = "live_position_valuation_unavailable"
    snapshot = prior.model_copy(
        update={
            "free_usdt": usdt.free,
            "locked_usdt": usdt.locked,
            "open_orders": len(open_orders) + int(uncertain),
            "unmanaged_symbols": unexpected,
            "open_positions": int(trade is not None),
            "unresolved": uncertain or discrepancy,
            "reason": reason,
            "position_value": value,
            "position_mark_at": mark_at,
        }
    )
    high_water = row.high_water_usdt
    if not snapshot.reason:
        with localcontext(RISK_CONTEXT):
            high_water = max(high_water, snapshot.adjusted_equity(usdt.total + value))
    await db.execute(
        live_account.update().values(
            snapshot=snapshot.model_dump(mode="json"),
            checked_at=observed_at,
            high_water_usdt=high_water,
        )
    )
    if reason and reason != "live_position_refreshing" and reason != prior.reason:
        await record_live_event(
            db, "live_account_reconciliation", "blocked", target, {"reason": reason}
        )
    return snapshot


async def save_offer(
    db: AsyncConnection,
    row,
    mode: TradingModeState,
    candidate: Candidate,
    sizing: Sizing,
    terms: ApprovalTerms,
    expires_at: datetime,
) -> Offer:
    await set_live_scope(db, row.target, row.account)
    offer = Offer(
        signal_id=str(candidate.signal_id),
        symbol=candidate.symbol,
        strategy=candidate.evidence.decision.strategy.value,
        target=row.target,
        revision=uuid4(),
        mode_revision=mode.revision,
        expires_at=expires_at,
        sizing=sizing,
        terms=terms,
    )
    write = insert(live_proposals).values(
        target=row.target,
        account=row.account,
        signal_id=candidate.signal_id,
        revision=offer.revision,
        mode_revision=offer.mode_revision,
        expires_at=expires_at,
        terms=offer.model_dump(mode="json"),
    )
    await db.execute(
        write.on_conflict_do_update(
            index_elements=[
                live_proposals.c.target,
                live_proposals.c.account,
                live_proposals.c.signal_id,
            ],
            set_={
                key: write.excluded[key]
                for key in ("revision", "mode_revision", "expires_at", "terms")
            },
        )
    )
    return offer


async def store_trade(
    db: AsyncConnection,
    row,
    candidate: Candidate,
    offer: Offer,
    sizing: Sizing,
    asset: str,
    asset_balance: Decimal,
    *,
    approve: bool,
) -> tuple[UUID, LiveIntent | None]:
    existing = (
        await db.execute(
            select(live_trades.c.id).where(live_trades.c.candidate == candidate.key)
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing, None
    trade_id = uuid4()
    state = PositionState(
        status="entering" if approve else "rejected",
        asset=asset,
        sizing=sizing,
        strategy=candidate.evidence.decision.strategy.value,
        setup=candidate.setup(),
    )
    await db.execute(
        live_trades.insert().values(
            target=row.target,
            account=row.account,
            id=trade_id,
            candidate=candidate.key,
            signal_id=candidate.signal_id,
            approval_revision=offer.revision,
            instrument_id=candidate.instrument_id,
            symbol=candidate.symbol,
            active=approve,
            state=state.model_dump(mode="json"),
        )
    )
    if not approve:
        return trade_id, None
    snapshot = LiveSnapshot.model_validate(row.snapshot)
    if asset not in snapshot.expected_assets:
        snapshot = snapshot.model_copy(
            update={
                "expected_assets": {**snapshot.expected_assets, asset: asset_balance},
            }
        )
    await db.execute(
        live_account.update().values(snapshot=snapshot.model_dump(mode="json"))
    )
    return trade_id, await store_intent(
        db,
        row,
        trade_id,
        candidate.symbol,
        "entry",
        sizing.quantity,
        sizing.entry_limit,
    )


async def store_intent(
    db: AsyncConnection,
    row,
    trade_id: UUID,
    symbol: str,
    role: Role,
    quantity: Decimal,
    price: Decimal | None,
) -> LiveIntent:
    intent = LiveIntent(
        client_id=f"ye-{uuid4().hex}",
        symbol=symbol,
        role=role,
        quantity=quantity,
        price=price,
    )
    await db.execute(
        live_orders.insert().values(
            target=row.target,
            account=row.account,
            trade_id=trade_id,
            status="SUBMITTED",
            created_at=utc_now(),
            **intent.model_dump(),
        )
    )
    return intent


def order_intent(row) -> LiveIntent:
    return LiveIntent(
        client_id=row.client_id,
        symbol=row.symbol,
        role=row.role,
        quantity=row.quantity,
        price=row.price,
    )


async def apply_order_readback(
    db: AsyncConnection,
    account_row,
    trade,
    row,
    evidence: ExchangeEvidence,
) -> None:
    prior = ExchangeEvidence.model_validate(row.evidence) if row.evidence else None
    state = PositionState.model_validate(trade.state)
    if prior is not None and prior == evidence:
        return
    terminal_changed = row.status in TERMINAL and (
        prior is None
        or prior.order != evidence.order
        or tuple(item.fill for item in prior.fills)
        != tuple(item.fill for item in evidence.fills)
    )
    if terminal_changed or (
        prior is not None
        and (
            prior.order.exchange_id != evidence.order.exchange_id
            or {value.fill.exchange_id for value in prior.fills}
            - {value.fill.exchange_id for value in evidence.fills}
            or evidence.order.executed < prior.order.executed
        )
    ):
        raise SpotUnavailable("Spot order readback regressed")
    before = ledger_totals(prior.fills if prior else (), state.asset)
    after = ledger_totals(evidence.fills, state.asset)
    snapshot = LiveSnapshot.model_validate(account_row.snapshot)
    assets = dict(snapshot.expected_assets)
    with localcontext(RISK_CONTEXT):
        assets[state.asset] += after.base - before.base
        for values, direction in (
            (prior.fills if prior else (), 1),
            (evidence.fills, -1),
        ):
            for entry in values:
                asset = entry.fill.fee_asset
                if asset not in {state.asset, "USDT"} and asset in assets:
                    assets[asset] += direction * entry.fill.fee
        cash = snapshot.expected_usdt + after.cash - before.cash
    if any(value < 0 for value in assets.values()) or cash < 0:
        raise SpotUnavailable("A fill exceeds tracked balances")
    snapshot = snapshot.model_copy(
        update={"expected_usdt": cash, "expected_assets": assets}
    )
    await db.execute(
        live_account.update().values(snapshot=snapshot.model_dump(mode="json"))
    )
    await db.execute(
        live_orders.update()
        .where(live_orders.c.client_id == row.client_id)
        .values(
            status=evidence.order.status,
            exchange_id=str(evidence.order.exchange_id),
            evidence=evidence.model_dump(mode="json", by_alias=True),
        )
    )
    if prior is None or prior.order.status != evidence.order.status or before != after:
        await record_live_event(
            db,
            "live_order_reconciled",
            "success",
            row.client_id,
            {"symbol": row.symbol, "role": row.role, "status": evidence.order.status},
        )


async def save_trade(db: AsyncConnection, trade_id: UUID, state: PositionState) -> None:
    settled = state.status in {"closed", "residual"}
    values = {
        "state": state.model_dump(mode="json"),
        "active": state.status in {"entering", "open", "settling"},
    }
    if settled:
        prior = await db.scalar(
            select(live_trades.c.net_usdt).where(live_trades.c.id == trade_id)
        )
        net = state.realized.quantize(NANO)
        values.update(settled_at=utc_now(), net_usdt=net)
        if prior != net:
            snapshot = LiveSnapshot.model_validate(
                (
                    await db.execute(select(live_account.c.snapshot).with_for_update())
                ).scalar_one()
            )
            previous = prior or ZERO
            with localcontext(RISK_CONTEXT):
                snapshot = snapshot.model_copy(
                    update={
                        "realized_gains": snapshot.realized_gains
                        + max(net, ZERO)
                        - max(previous, ZERO),
                        "realized_losses": snapshot.realized_losses
                        + max(-net, ZERO)
                        - max(-previous, ZERO),
                    }
                )
            await db.execute(
                live_account.update().values(snapshot=snapshot.model_dump(mode="json"))
            )
    await db.execute(
        live_trades.update().where(live_trades.c.id == trade_id).values(**values)
    )


def pending_orders(rows) -> list:
    return [row for row in rows if row.status in IN_FLIGHT]


def verified_stop(rows):
    stops = [
        row
        for row in rows
        if row.role == "stop"
        and row.status in ACTIVE
        and row.evidence
        and row.status == "NEW"
    ]
    return stops[0] if len(stops) == 1 else None
