"""Verify owner-directed Live accounting adjustments using signed Spot reads."""

import re
from asyncio import gather
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, localcontext
from typing import Any
from uuid import UUID

from app.models.schema import live_account, live_orders, live_trades
from app.services.auth import AuthService
from app.services.binance_spot import (
    EXCHANGE_TERMINAL,
    TERMINAL,
    SpotAccount,
    SpotClient,
    SpotFill,
    SpotMissing,
    SpotUnavailable,
)
from app.services.live_account import (
    ACCOUNT_MAX_AGE,
    LiveSnapshot,
    binding,
    record_live_event,
    set_live_scope,
)
from app.services.live_entries import LiveDenial, manual
from app.services.live_ledger import (
    ExchangeEvidence,
    FillValue,
    LiveIntent,
    check_exchange_order,
    ledger_totals,
)
from app.services.live_store import (
    NANO,
    PositionState,
    active_trade,
    apply_order_readback,
    recorded_orders,
    save_account_observation,
    save_trade,
    utc_now,
)
from app.services.live_worker import inspect_order, project_position
from app.services.market_store import epoch_ms
from app.services.risk_engine import RISK_CONTEXT, ZERO
from app.services.trading import Environment
from app.services.trading_modes import TradingModeState, read_mode_state
from sqlalchemy import Numeric, Row, cast, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

CLIENT_ID = re.compile(r"[A-Za-z0-9._:/-]{1,36}")


@dataclass(frozen=True)
class RecoveryAccess:
    target: str
    mode_revision: datetime
    auth: AuthService
    token: str | None
    owner: int
    correlation: UUID

    async def lock_session(self, db: AsyncConnection) -> None:
        access = await self.auth.lock_active_session(db, self.token)
        if access is None or access.owner_id != self.owner:
            raise LiveDenial("live_session_changed")

    async def audit(
        self, db: AsyncConnection, event: str, subject: str, details: dict[str, str]
    ) -> None:
        if not await self.auth.record_session_activity(db, self.token, self.owner):
            raise LiveDenial("live_session_changed")
        await record_live_event(
            db,
            event,
            "success",
            subject,
            {"exchange_target": self.target, **details},
            actor=self.owner,
            correlation=self.correlation,
        )


async def recovery_scope(
    db: AsyncConnection,
    access: RecoveryAccess,
    *,
    for_write: bool = False,
) -> tuple[Row[Any], TradingModeState]:
    mode = await read_mode_state(db, lock=for_write, for_write=for_write)
    if mode.revision != access.mode_revision:
        raise LiveDenial("live_recovery_changed")
    if for_write:
        await access.lock_session(db)
    row = await binding(db)
    if row is None or row.target != access.target:
        raise LiveDenial("live_account_unreconciled")
    await set_live_scope(db, row.target, row.account)
    return row, mode


def expected_balances(row: Row[Any]) -> tuple[Decimal, dict[str, Decimal]]:
    snapshot = LiveSnapshot.model_validate(row.snapshot)
    return snapshot.expected_usdt, snapshot.expected_assets


def confirm_observation(
    row: Row[Any], prior: Row[Any], account: SpotAccount, observed_at: datetime
) -> None:
    if (
        row.account != str(account.uid)
        or row.account != prior.account
        or expected_balances(row) != expected_balances(prior)
        or row.checked_at > observed_at
        or not observed_at <= utc_now() < observed_at + ACCOUNT_MAX_AGE
    ):
        raise LiveDenial("live_recovery_changed")


def funding_increase(snapshot: LiveSnapshot) -> Decimal | None:
    if (
        snapshot.reason != "live_balances_unreconciled"
        or snapshot.open_orders
        or snapshot.locked_usdt
    ):
        return None
    with localcontext(RISK_CONTEXT):
        increase = snapshot.free_usdt + snapshot.locked_usdt - snapshot.expected_usdt
    return increase if increase > ZERO else None


async def confirm_funding(
    database: AsyncEngine, client: SpotClient, access: RecoveryAccess, amount: Decimal
) -> None:
    async with database.begin() as db:
        prior, _ = await recovery_scope(db, access)
        if await active_trade(db) is not None:
            raise LiveDenial("live_funding_busy")
    await client.verify_permissions()
    observed_at = utc_now()
    account, open_orders = await gather(client.account(), client.open_orders())
    async with database.begin() as db:
        row, _ = await recovery_scope(db, access, for_write=True)
        confirm_observation(row, prior, account, observed_at)
        pending = select(exists().where(live_orders.c.status.not_in(TERMINAL)))
        if (
            open_orders
            or await active_trade(db) is not None
            or await db.scalar(pending)
        ):
            raise LiveDenial("live_funding_busy")
        snapshot = LiveSnapshot.model_validate(row.snapshot)
        usdt = account.balance("USDT")
        with localcontext(RISK_CONTEXT):
            total = usdt.total
            if (
                usdt.locked
                or amount <= ZERO
                or total - snapshot.expected_usdt != amount
                or any(
                    account.balance(asset).total != quantity
                    for asset, quantity in snapshot.expected_assets.items()
                )
            ):
                raise LiveDenial("live_funding_mismatch")
            cumulative = snapshot.funding_usdt + amount
        establishes_baseline = (
            row.starting_usdt
            == row.high_water_usdt
            == snapshot.expected_usdt
            == snapshot.funding_usdt
            == ZERO
        )
        opening_funding = (
            amount if establishes_baseline else snapshot.opening_funding_usdt
        )
        snapshot = snapshot.model_copy(
            update={
                "expected_usdt": total,
                "funding_usdt": cumulative,
                "opening_funding_usdt": opening_funding,
                "free_usdt": usdt.free,
                "locked_usdt": usdt.locked,
                "open_positions": 0,
                "open_orders": 0,
                "unmanaged_symbols": (),
                "position_value": ZERO,
                "unresolved": False,
                "reason": None
                if account.can_trade
                else "live_account_trading_unavailable",
            }
        )
        await db.execute(
            live_account.update().values(
                high_water_usdt=amount if establishes_baseline else row.high_water_usdt,
                snapshot=snapshot.model_dump(mode="json"),
                checked_at=observed_at,
            )
        )
        await access.audit(
            db,
            "live_owner_funding",
            access.target,
            {"increase_usdt": format(amount, "f")},
        )


async def read_external_sale(
    client: SpotClient, trade: Row[Any], exchange_id: int, asset: str
) -> tuple[LiveIntent, ExchangeEvidence]:
    try:
        order = await client.order(trade.symbol, exchange_id=exchange_id)
    except SpotMissing:
        raise LiveDenial("live_recovery_order_unverified") from None
    if (
        order.status != "FILLED"
        or order.kind not in {"MARKET", "LIMIT"}
        or order.side != "SELL"
        or not CLIENT_ID.fullmatch(order.client_id)
        or order.client_id.startswith("ye-")
    ):
        raise LiveDenial("live_recovery_order_unverified")
    intent = LiveIntent(
        client_id=order.client_id,
        symbol=trade.symbol,
        role="exit",
        quantity=order.quantity,
        price=order.price if order.kind == "LIMIT" else None,
    )
    fills = await client.fills(trade.symbol, exchange_id)
    try:
        check_exchange_order(
            intent, order, fills, exchange_id=exchange_id, allow_external_limit=True
        )
    except SpotUnavailable:
        raise LiveDenial("live_recovery_order_unverified") from None
    amounts = tuple(
        FillValue(
            fill=fill,
            fee_value=None
            if fill.fee and fill.fee_asset not in {asset, "USDT"}
            else ZERO,
        )
        for fill in sorted(fills, key=lambda fill: fill.exchange_id)
    )
    return intent, ExchangeEvidence(order=order, fills=amounts)


async def value_recovery_fees(
    client: SpotClient, evidence: tuple[ExchangeEvidence, ...]
) -> tuple[ExchangeEvidence, ...]:
    assets = sorted(
        {
            item.fill.fee_asset
            for order in evidence
            for item in order.fills
            if item.fee_value is None
        }
    )
    books = await gather(*(client.book(f"{asset}USDT") for asset in assets))
    prices = {asset: book.ask for asset, book in zip(assets, books, strict=True)}
    with localcontext(RISK_CONTEXT):
        return tuple(
            order.model_copy(
                update={
                    "fills": tuple(
                        item.model_copy(
                            update={
                                "fee_value": (
                                    item.fill.fee * prices[item.fill.fee_asset]
                                ).quantize(NANO)
                            }
                        )
                        if item.fee_value is None
                        else item
                        for item in order.fills
                    )
                }
            )
            for order in evidence
        )


async def recovery_trade(
    db: AsyncConnection, trade_id: UUID, mode: TradingModeState
) -> Row[Any]:
    active = await active_trade(db)
    if active is not None and active.id == trade_id:
        if not manual(mode):
            raise LiveDenial("live_manual_required")
        return active
    if mode.environment != Environment.PAPER and not manual(mode):
        raise LiveDenial("live_manual_required")
    residual = (
        await db.execute(
            select(live_trades).where(
                live_trades.c.id == trade_id,
                ~live_trades.c.active,
                live_trades.c.state["status"].astext == "residual",
            )
        )
    ).one_or_none()
    if residual is None:
        raise LiveDenial("live_recovery_changed")
    if active is not None or await db.scalar(
        select(exists().where(live_orders.c.status.not_in(TERMINAL)))
    ):
        raise LiveDenial("live_recovery_working_orders")
    return residual


async def check_retained_balances(
    db: AsyncConnection, trade_id: UUID, sale: ExchangeEvidence, account: SpotAccount
) -> None:
    charged_assets = {item.fill.fee_asset for item in sale.fills if item.fill.fee}
    if not charged_assets:
        return
    asset = live_trades.c.state["asset"].astext
    reserves = await db.execute(
        select(
            asset,
            func.sum(cast(live_trades.c.state["position"]["quantity"].astext, Numeric)),
        )
        .where(
            asset.in_(charged_assets),
            live_trades.c.state["status"].astext == "residual",
            live_trades.c.id != trade_id,
        )
        .group_by(asset)
    )
    with localcontext(RISK_CONTEXT):
        if any(account.balance(name).total < quantity for name, quantity in reserves):
            raise LiveDenial("live_recovery_inventory_mismatch")


async def verify_recovery_history(
    db: AsyncConnection,
    trade: Row[Any],
    expected: dict[int, SpotFill],
    history: tuple[SpotFill, ...],
) -> None:
    seen = {fill.exchange_id: fill for fill in history}
    if len(history) != len(seen) or any(
        seen.get(key) != fill for key, fill in expected.items()
    ):
        raise LiveDenial("live_recovery_order_unverified")
    extra = seen.keys() - expected.keys()
    if not extra:
        return
    if trade.active:
        raise LiveDenial("live_recovery_order_unverified")

    # A later managed trade on this pair can follow retirement of the residual.
    order_ids = {str(seen[key].order_id) for key in extra}
    recorded = await db.scalars(
        select(live_orders.c.evidence).where(
            live_orders.c.symbol == trade.symbol,
            live_orders.c.trade_id != trade.id,
            live_orders.c.exchange_id.in_(order_ids),
            live_orders.c.status.in_(EXCHANGE_TERMINAL),
            live_orders.c.evidence != {},
        )
    )
    first_id = min(expected)
    known = [
        item.fill
        for evidence in recorded
        for item in ExchangeEvidence.model_validate(evidence).fills
        if item.fill.exchange_id >= first_id
    ]
    if len(known) != len(extra) or {fill.exchange_id: fill for fill in known} != {
        key: seen[key] for key in extra
    }:
        raise LiveDenial("live_recovery_order_unverified")


async def recover_close(
    database: AsyncEngine,
    client: SpotClient,
    access: RecoveryAccess,
    trade_id: UUID,
    exchange_id: int,
) -> None:
    async with database.begin() as db:
        prior, mode = await recovery_scope(db, access)
        trade = await recovery_trade(db, trade_id, mode)
        orders = await recorded_orders(db, trade_id)
    was_active = trade.active
    asset = PositionState.model_validate(trade.state).asset
    await client.verify_permissions()
    readbacks = []
    for order in orders:
        if order.status not in TERMINAL and (
            order.status == "SUBMITTED" or order.exchange_id is None
        ):
            raise LiveDenial("live_recovery_working_orders")
        if order.evidence or order.status not in TERMINAL:
            result = await inspect_order(client, order, asset)
            if result.order.status not in EXCHANGE_TERMINAL:
                raise LiveDenial("live_recovery_working_orders")
            readbacks.append((order, result))
        elif order.status in EXCHANGE_TERMINAL - {"REJECTED"}:
            raise LiveDenial("live_recovery_order_unverified")

    intent, sale = await read_external_sale(client, trade, exchange_id, asset)
    sale, *managed = await value_recovery_fees(
        client, (sale, *(evidence for _, evidence in readbacks))
    )
    fills = tuple(item.fill for evidence in managed for item in evidence.fills)
    observed_at = utc_now()
    expected_fills = {fill.exchange_id: fill for fill in fills}
    most_recent_id = max(expected_fills, default=-1)
    most_recent_ms = max((fill.executed_ms for fill in fills), default=0)
    if (
        not fills
        or len(fills) != len(expected_fills)
        or any(
            item.fill.exchange_id <= most_recent_id
            or not most_recent_ms <= item.fill.executed_ms <= epoch_ms(observed_at)
            for item in sale.fills
        )
    ):
        raise LiveDenial("live_recovery_order_unverified")

    history, account, open_orders = await gather(
        client.fills_since(trade.symbol, min(expected_fills)),
        client.account(),
        client.open_orders(),
    )
    if open_orders:
        raise LiveDenial("live_recovery_working_orders")
    expected_fills.update((item.fill.exchange_id, item.fill) for item in sale.fills)
    async with database.begin() as db:
        row, mode = await recovery_scope(db, access, for_write=True)
        trade = await recovery_trade(db, trade_id, mode)
        confirm_observation(row, prior, account, observed_at)
        if trade.active != was_active or orders != await recorded_orders(db, trade_id):
            raise LiveDenial("live_recovery_changed")
        await verify_recovery_history(db, trade, expected_fills, history)
        duplicate = select(
            exists().where(
                or_(
                    live_orders.c.client_id == intent.client_id,
                    (live_orders.c.symbol == intent.symbol)
                    & (live_orders.c.exchange_id == str(exchange_id)),
                )
            )
        )
        if await db.scalar(duplicate):
            raise LiveDenial("live_recovery_order_unverified")

        account_query = select(live_account)
        for (original, _), evidence in zip(readbacks, managed, strict=True):
            await apply_order_readback(db, row, trade, original, evidence)
            row = (await db.execute(account_query)).one()
        updated = await recorded_orders(db, trade_id)
        remaining = project_position(trade, updated).position
        retained = None if was_active else PositionState.model_validate(trade.state)
        totals = ledger_totals(sale.fills, asset)
        if (
            remaining is None
            or remaining.quantity <= ZERO
            or totals.quantity > remaining.quantity
            or (
                retained is not None
                and (
                    retained.position is None
                    or retained.position.quantity != remaining.quantity
                )
            )
            or (
                totals.quantity != remaining.quantity
                and -totals.base != remaining.quantity
            )
        ):
            raise LiveDenial("live_recovery_inventory_mismatch")

        imported = (
            await db.execute(
                live_orders.insert()
                .values(
                    target=row.target,
                    account=row.account,
                    trade_id=trade_id,
                    status="SUBMITTED",
                    **intent.model_dump(),
                )
                .returning(live_orders)
            )
        ).one()
        await apply_order_readback(db, row, trade, imported, sale)
        row = (await db.execute(account_query)).one()
        cash, assets = expected_balances(row)
        with localcontext(RISK_CONTEXT):
            if account.balance("USDT").total != cash or any(
                account.balance(name).total != quantity
                for name, quantity in assets.items()
            ):
                raise LiveDenial("live_recovery_inventory_mismatch")

        closed = project_position(trade, await recorded_orders(db, trade_id))
        if closed.status != "closed" or (
            retained is not None
            and closed.realizations[: len(retained.realizations)]
            != retained.realizations
        ):
            raise LiveDenial("live_recovery_inventory_mismatch")
        if retained is not None:
            await check_retained_balances(db, trade_id, sale, account)
        position = closed.position
        await save_trade(
            db,
            trade_id,
            closed.model_copy(
                update={
                    "alert": None,
                    "next_action": None,
                    "cancel_id": None,
                    "residual_checked_at": None,
                    "position": position.model_copy(update={"dust": None})
                    if position
                    else None,
                }
            ),
        )
        await save_account_observation(db, access.target, account, (), observed_at)
        await access.audit(
            db,
            "live_owner_close_recovery",
            str(trade_id),
            {"symbol": trade.symbol, "exchange_order_id": str(exchange_id)},
        )
