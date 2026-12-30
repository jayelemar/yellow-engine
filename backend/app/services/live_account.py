"""Account scope and the Live view of the deterministic risk engine."""

from datetime import datetime, time, timedelta
from decimal import Decimal, localcontext
from uuid import UUID, uuid4

from app.core.config import settings
from app.models.schema import live_account
from app.services.audit import append_audit
from app.services.risk_engine import (
    MANILA,
    RISK_CONTEXT,
    ZERO,
    Account,
    Policy,
    RiskModel,
    loss_windows,
    next_loss_boundary,
)
from app.services.trading import Environment, set_trading_environment
from pydantic import AwareDatetime, Field
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncConnection

ACCOUNT_MAX_AGE = timedelta(seconds=20)


class LiveSnapshot(RiskModel):
    free_usdt: Decimal
    locked_usdt: Decimal
    expected_usdt: Decimal
    funding_usdt: Decimal = ZERO
    opening_funding_usdt: Decimal = ZERO
    expected_assets: dict[str, Decimal] = Field(default_factory=dict)
    position_value: Decimal = ZERO
    position_mark_at: AwareDatetime | None = None
    realized_gains: Decimal = ZERO
    realized_losses: Decimal = ZERO
    open_positions: int = 0
    open_orders: int = 0
    unmanaged_symbols: tuple[str, ...] = ()
    unresolved: bool = False
    reason: str | None = None

    def position_valuation_current(self, now: datetime) -> bool:
        mark_at = self.position_mark_at
        return self.open_positions == 0 or (
            mark_at is not None and mark_at <= now < mark_at + ACCOUNT_MAX_AGE
        )

    def adjusted_equity(self, equity: Decimal) -> Decimal:
        with localcontext(RISK_CONTEXT):
            return equity - (self.funding_usdt - self.opening_funding_usdt)


async def binding(db: AsyncConnection):
    await set_trading_environment(db, Environment.LIVE)
    return (await db.execute(select(live_account))).one_or_none()


async def set_live_scope(db: AsyncConnection, target: str, account: str) -> None:
    await set_trading_environment(db, Environment.LIVE)
    await db.execute(
        text(
            "SELECT set_config('yellow.live_target', :target, true), "
            "set_config('yellow.live_account', :account, true)"
        ),
        {"target": target, "account": account},
    )


async def risk_account(
    db: AsyncConnection, policy: Policy, now: datetime
) -> Account | None:
    if settings.binance_spot_target == "disabled":
        return None
    row = await binding(db)
    if row is None or row.target != settings.binance_spot_target:
        return None
    return await project_account(db, row, policy, now)


async def project_account(
    db: AsyncConnection, row, policy: Policy, now: datetime
) -> Account:
    await set_live_scope(db, row.target, row.account)
    observed = row.checked_at
    day, week = loss_windows(now)
    snapshot = LiveSnapshot.model_validate(row.snapshot)
    day_start = datetime.combine(day, time(), MANILA)
    week_start = datetime.combine(week, time(), MANILA)
    gains, losses = snapshot.realized_gains, snapshot.realized_losses
    daily, weekly = (
        await db.execute(
            text(
                "SELECT COALESCE(SUM(fill.net) FILTER "
                "(WHERE fill.occurred_at >= :day), 0), "
                "COALESCE(SUM(fill.net), 0) FROM live_trades "
                "CROSS JOIN LATERAL jsonb_to_recordset(state->'realizations') "
                "AS fill(occurred_at timestamptz, net numeric) "
                "WHERE (active OR (net_usdt IS NOT NULL AND settled_at >= :week)) "
                "AND fill.occurred_at >= :week AND fill.occurred_at <= :now"
            ),
            {"day": day_start, "week": week_start, "now": now},
        )
    ).one()
    with localcontext(RISK_CONTEXT):
        reinvested = (gains * policy.reinvestment).quantize(Decimal("1e-18"))
        equity = snapshot.free_usdt + snapshot.locked_usdt + snapshot.position_value
        net_deposits = row.starting_usdt + snapshot.funding_usdt
    expires_at = min(observed + ACCOUNT_MAX_AGE, next_loss_boundary(observed))
    if snapshot.position_mark_at is not None:
        expires_at = min(expires_at, snapshot.position_mark_at + ACCOUNT_MAX_AGE)
    return Account(
        environment=Environment.LIVE,
        source="binance_spot",
        revision=observed.isoformat(),
        observed_at=observed,
        expires_at=expires_at,
        reconciled=row.high_water_usdt > ZERO
        and not snapshot.unresolved
        and snapshot.reason is None
        and snapshot.position_valuation_current(now),
        free_usdt=snapshot.free_usdt,
        net_deposits=net_deposits,
        realized_gains=gains,
        realized_losses=losses,
        reinvested_profit=reinvested,
        withdrawable_profit=gains - reinvested,
        equity=equity,
        adjusted_equity=snapshot.adjusted_equity(equity),
        high_water_equity=max(row.high_water_usdt, Decimal("0.000000000000000001")),
        day=day,
        week=week,
        daily_net=daily,
        weekly_net=weekly,
        open_positions=snapshot.open_positions,
        unresolved_entries=snapshot.open_orders,
        entry_fee_bps=policy.fee_bps,
        exit_fee_bps=policy.fee_bps,
    )


async def record_live_event(
    db: AsyncConnection,
    event: str,
    outcome: str,
    target: str,
    details: dict[str, str],
    *,
    actor: int | None = None,
    correlation: UUID | None = None,
) -> None:
    await append_audit(
        db,
        event,
        outcome,
        correlation or uuid4(),
        category="decision" if event == "live_owner_approval" else "order",
        target=target,
        actor_id=actor,
        environment=Environment.LIVE.value,
        details=details,
    )
