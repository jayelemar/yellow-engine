"""Risk evidence, scoped policy and transition persistence."""

from datetime import datetime
from decimal import Decimal, localcontext
from uuid import UUID, uuid4

from app.models.schema import (
    fills,
    market_risk_status,
    market_universes,
    market_worker_status,
    orders,
    positions,
    risk_control,
    risk_events,
    risk_settings,
)
from app.services.audit import append_audit
from app.services.live_account import risk_account as live_risk_account
from app.services.market_store import WORKER_STALE_AFTER
from app.services.paper_account import reconciled_account
from app.services.risk_engine import (
    RISK_CONTEXT,
    ZERO,
    Account,
    Capital,
    Decision,
    FxQuote,
    MarketRisk,
    Policy,
    PositiveAmount,
    Protection,
    Reason,
    RiskModel,
    assess_protection,
    drawdown,
    entry_reasons,
    loss_windows,
    next_loss_boundary,
    risk_capital,
)
from app.services.trading import Environment, set_trading_environment
from app.services.trading_modes import TradingModeState
from pydantic import AwareDatetime, Field
from sqlalchemy import exists, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection


class RiskStatus(RiskModel):
    environment: Environment
    mode_revision: AwareDatetime
    policy_revision: int
    server_time: AwareDatetime
    policy: Policy
    funding_fx: FxQuote | None
    fx_current: bool
    conversion_preview: PositiveAmount | None
    spendable_php: Decimal | None
    realized_net_usdt: Decimal | None
    market: MarketRisk
    account: Account | None
    capital: Capital | None
    protection: Protection
    can_acknowledge: bool
    exposure_assessment_required: bool
    reasons: tuple[Reason, ...]
    paper_integrity: bool = True
    paper_exposure: dict[str, Decimal] = Field(default_factory=dict)


class RiskRejected(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


async def read_public_risk(db: AsyncConnection, now: datetime) -> MarketRisk:
    latest_publication = (
        select(market_universes.c.published_at)
        .order_by(market_universes.c.utc_date.desc())
        .limit(1)
        .scalar_subquery()
    )
    snapshot = (
        await db.execute(
            select(market_risk_status.c.assessment)
            .join(
                market_worker_status,
                market_worker_status.c.id == market_risk_status.c.id,
            )
            .where(
                market_risk_status.c.published_at == latest_publication,
                market_worker_status.c.connection == "connected",
                market_worker_status.c.updated_at == market_risk_status.c.observed_at,
                market_worker_status.c.snapshot_id == market_risk_status.c.snapshot_id,
            )
        )
    ).scalar_one_or_none()
    if snapshot is not None:
        market = MarketRisk.model_validate(snapshot)
        if market.current(now):
            return market
    return MarketRisk(observed_at=now, expires_at=now)


async def record_public_risk(
    db: AsyncConnection,
    published_at: datetime,
    market: MarketRisk,
) -> int:
    snapshot_id = (
        await db.execute(
            select(market_worker_status.c.snapshot_id).where(
                market_worker_status.c.id == 1,
            )
        )
    ).scalar_one()
    if snapshot_id is None:
        raise ValueError("Market publication is missing its snapshot ID")
    change = insert(market_risk_status).values(
        id=1,
        published_at=published_at,
        observed_at=market.observed_at,
        snapshot_id=snapshot_id,
        assessment=market.model_dump(mode="json"),
    )
    await db.execute(
        change.on_conflict_do_update(
            index_elements=[market_risk_status.c.id],
            set_={
                name: change.excluded[name]
                for name in ("published_at", "observed_at", "snapshot_id", "assessment")
            },
            where=market_risk_status.c.observed_at <= change.excluded.observed_at,
        )
    )
    return snapshot_id


async def configured_account(
    db: AsyncConnection,
    mode: TradingModeState,
    policy: Policy,
    revision: int,
    now: datetime,
) -> tuple[Account | None, dict[str, Decimal], bool]:
    if mode.environment == Environment.LIVE:
        return await live_risk_account(db, policy, now), {}, True
    if policy.opening_usdt is None:
        return None, {}, True
    paper, exposure, integrity = await reconciled_account(db, policy, now)
    if paper is not None:
        return paper, exposure, integrity
    activity = (
        await db.execute(
            select(
                exists().where(orders.c.environment == mode.environment),
                exists().where(positions.c.environment == mode.environment),
                exists().where(fills.c.environment == mode.environment),
            )
        )
    ).one()
    if any(activity):
        return None, {}, False
    day, week = loss_windows(now)
    account = Account(
        environment=mode.environment,
        source="paper_opening_balance",
        revision=f"paper:{revision}:{day}",
        observed_at=now,
        expires_at=min(next_loss_boundary(now), now + WORKER_STALE_AFTER),
        reconciled=True,
        free_usdt=policy.opening_usdt,
        net_deposits=policy.opening_usdt,
        realized_gains=ZERO,
        realized_losses=ZERO,
        reinvested_profit=ZERO,
        withdrawable_profit=ZERO,
        equity=policy.opening_usdt,
        adjusted_equity=policy.opening_usdt,
        high_water_equity=policy.opening_usdt,
        day=day,
        week=week,
        daily_net=ZERO,
        weekly_net=ZERO,
        open_positions=0,
        unresolved_entries=0,
        entry_fee_bps=policy.fee_bps,
        exit_fee_bps=policy.fee_bps,
        open_symbol_orders=0,
        open_exchange_orders=0,
        symbol_exposure=ZERO,
    )
    return account, {}, True


def may_acknowledge(
    protection: Protection,
    policy: Policy,
    account: Account | None,
    now: datetime,
    environment: Environment,
) -> bool:
    return (
        protection.drawdown
        and protection.drawdown_limit is not None
        and policy.max_drawdown is not None
        and account is not None
        and account.current(now, environment)
        and drawdown(account) < min(protection.drawdown_limit, policy.max_drawdown)
    )


async def risk_status(
    db: AsyncConnection,
    mode: TradingModeState,
    now: datetime,
    market: MarketRisk | None = None,
    *,
    for_write: bool = False,
) -> RiskStatus:
    await set_trading_environment(db, mode.environment)
    query = select(risk_settings).where(risk_settings.c.environment == mode.environment)
    settings = (await db.execute(query.with_for_update() if for_write else query)).one()
    control = (
        await db.execute(
            select(risk_control.c.protection).where(
                risk_control.c.environment == mode.environment,
            )
        )
    ).scalar_one()
    policy = Policy.model_validate(settings.policy)
    account, paper_exposure, paper_integrity = await configured_account(
        db, mode, policy, settings.revision, now
    )
    fx_current = policy.fx is not None and policy.fx.current(now)
    conversion = (
        policy.fx.convert(policy.starting_php, now)
        if fx_current and policy.fx
        else None
    )
    if conversion is not None and (conversion <= 0 or conversion >= 10**12):
        conversion = None
    market = market or await read_public_risk(db, now)
    protection = Protection.model_validate(control)
    reasons = entry_reasons(now, mode.environment, policy, account, market, protection)
    has_exposure = (
        account.open_positions > 0
        if account is not None
        else await db.scalar(
            select(
                exists().where(
                    positions.c.environment == mode.environment,
                    positions.c.closed_at.is_(None),
                )
            )
        )
    )
    capital = risk_capital(policy, account) if account else None
    spendable_php = None
    realized_net = None
    if account is not None:
        with localcontext(RISK_CONTEXT):
            realized_net = account.realized_gains - account.realized_losses
    if capital is not None and fx_current and policy.fx is not None:
        with localcontext(RISK_CONTEXT):
            spendable_php = (capital.spendable * policy.fx.php_per_usdt).quantize(
                Decimal("0.01")
            )
    return RiskStatus(
        environment=mode.environment,
        mode_revision=mode.revision,
        policy_revision=settings.revision,
        server_time=now,
        policy=policy,
        funding_fx=(
            FxQuote.model_validate(settings.funding_fx)
            if settings.funding_fx is not None
            else None
        ),
        fx_current=fx_current,
        conversion_preview=conversion,
        spendable_php=spendable_php,
        realized_net_usdt=realized_net,
        market=market,
        account=account,
        capital=capital,
        protection=protection,
        can_acknowledge=may_acknowledge(
            protection, policy, account, now, mode.environment
        ),
        exposure_assessment_required=bool(has_exposure and reasons),
        reasons=reasons,
        paper_exposure=paper_exposure,
        paper_integrity=paper_integrity,
    )


async def record_risk_event(
    db: AsyncConnection,
    mode: TradingModeState,
    kind: str,
    details: dict,
    *,
    actor_id: int | None = None,
    correlation_id: UUID | None = None,
    outcome: str = "success",
) -> None:
    await db.execute(
        risk_events.insert().values(
            environment=mode.environment,
            operation_mode=mode.operation_mode,
            kind=kind,
            details=details,
        )
    )
    await append_audit(
        db,
        kind,
        outcome,
        correlation_id or uuid4(),
        category="risk",
        target="entry_risk",
        actor_id=actor_id,
        environment=mode.environment,
        details=details,
    )


async def publish_risk_transitions(
    db: AsyncConnection,
    mode: TradingModeState,
    status: RiskStatus,
    decisions: dict[str, Decision] | None = None,
) -> None:
    applied = assess_protection(
        status.server_time,
        status.policy,
        status.account,
        status.protection,
        mode.environment,
    )
    saved = (
        await db.execute(
            select(risk_control)
            .where(
                risk_control.c.environment == mode.environment,
            )
            .with_for_update()
        )
    ).one()
    reasons = sorted({reason.code for reason in status.reasons})
    before_market = set(saved.last_reasons)
    prior = Protection.model_validate(saved.protection)
    if before_market != set(reasons) or prior != applied:
        await record_risk_event(
            db,
            mode,
            "entry_risk_transition",
            {
                "from": sorted(before_market),
                "to": reasons,
                "reasons": [
                    reason.model_dump(mode="json") for reason in status.reasons
                ],
                "market": status.market.model_dump(mode="json"),
                "exposure_assessment_required": status.exposure_assessment_required,
                "protection": applied.model_dump(mode="json"),
                "policy_revision": status.policy_revision,
            },
        )
    current = saved.last_decisions
    if decisions is not None:
        current = {}
        for key, decision in decisions.items():
            codes = sorted(reason.code for reason in decision.reasons)
            identity = {"proposal": decision.proposal_id, "reasons": codes}
            if decision.approved:
                identity["policy_revision"] = decision.policy_revision
            previous = saved.last_decisions.get(key, {})
            if {
                name: value
                for name, value in previous.items()
                if name != "proposal_revision"
            } != identity:
                await record_risk_event(
                    db,
                    mode,
                    "proposal_risk_decision",
                    decision.model_dump(mode="json"),
                    outcome="approved" if decision.approved else "rejected",
                )
            current[key] = (
                {**identity, "proposal_revision": decision.proposal_revision}
                if decision.approved
                else identity
            )
        for key, previous in saved.last_decisions.items():
            if key not in current and not previous["reasons"]:
                await record_risk_event(
                    db,
                    mode,
                    "proposal_risk_decision",
                    {
                        "proposal_id": previous["proposal"],
                        "reasons": ["proposal_not_current"],
                    },
                    outcome="rejected",
                )
    if (
        reasons != saved.last_reasons
        or prior != applied
        or current != saved.last_decisions
    ):
        await db.execute(
            risk_control.update()
            .where(
                risk_control.c.environment == mode.environment,
            )
            .values(
                protection=applied.model_dump(mode="json"),
                last_reasons=reasons,
                last_decisions=current,
            )
        )


async def published_proposal_decisions(
    db: AsyncConnection, mode: TradingModeState
) -> dict:
    return (
        await db.execute(
            select(risk_control.c.last_decisions).where(
                risk_control.c.environment == mode.environment,
            )
        )
    ).scalar_one()


async def record_loss_window_recovery(
    db: AsyncConnection,
    mode: TradingModeState,
    protection: Protection,
    actor_id: int,
    correlation_id: UUID,
) -> None:
    """Record recovery under the risk settings lock for the approved entry."""
    recovered = protection.model_dump(mode="json")
    await db.execute(
        risk_control.update()
        .where(risk_control.c.environment == mode.environment)
        .values(protection=recovered)
    )
    await record_risk_event(
        db,
        mode,
        "entry_risk_loss_windows_recovered",
        {"protection": recovered},
        actor_id=actor_id,
        correlation_id=correlation_id,
    )


async def change_policy(
    db: AsyncConnection,
    mode: TradingModeState,
    status: RiskStatus,
    policy: Policy,
    funding_fx: FxQuote | None,
    actor_id: int,
    correlation_id: UUID,
) -> None:
    changed = sorted(
        name
        for name in Policy.model_fields
        if getattr(policy, name) != getattr(status.policy, name)
    )
    if not changed and funding_fx == status.funding_fx:
        return
    await publish_risk_transitions(db, mode, status)
    revision = status.policy_revision + 1
    await db.execute(
        risk_settings.update()
        .where(
            risk_settings.c.environment == mode.environment,
        )
        .values(
            revision=revision,
            policy=policy.model_dump(mode="json"),
            funding_fx=funding_fx.model_dump(mode="json") if funding_fx else None,
        )
    )
    await record_risk_event(
        db,
        mode,
        "risk_settings_changed",
        {
            "revision": revision,
            "fields": changed,
            "confirmed_fx_budget": funding_fx is not None,
        },
        actor_id=actor_id,
        correlation_id=correlation_id,
    )


async def acknowledge_protection(
    db: AsyncConnection,
    mode: TradingModeState,
    status: RiskStatus,
    actor_id: int,
    correlation_id: UUID,
) -> None:
    if not status.can_acknowledge:
        raise RiskRejected("risk_protection_active")
    updated = status.protection.model_copy(
        update={"drawdown": False, "drawdown_limit": None, "drawdown_value": None}
    )
    await db.execute(
        risk_control.update()
        .where(
            risk_control.c.environment == mode.environment,
        )
        .values(protection=updated.model_dump(mode="json"))
    )
    revision = status.policy_revision + 1
    await db.execute(
        risk_settings.update()
        .where(
            risk_settings.c.environment == mode.environment,
        )
        .values(revision=revision)
    )
    await record_risk_event(
        db,
        mode,
        "risk_protection_acknowledged",
        {"policy_revision": revision},
        actor_id=actor_id,
        correlation_id=correlation_id,
    )
