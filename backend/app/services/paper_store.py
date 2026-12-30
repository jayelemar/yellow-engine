"""Phase 7 transaction boundary for Paper entries and position management."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, localcontext
from uuid import UUID

from app.core.market_constants import MarketSettings
from app.models.schema import (
    fills,
    market_candles,
    market_instruments,
    market_pair_status,
    market_worker_status,
    orders,
    paper_approvals,
    paper_fill_allocations,
    paper_journal,
    paper_positions,
    positions,
    signals,
    trade_plans,
)
from app.services.market_store import (
    PAIR_STALE_AFTER,
    WORKER_LOCK,
    WORKER_STALE_AFTER,
    epoch_ms,
    lease_tenure,
    lease_tenures,
    lock_paper_publication,
    utc_from_ms,
)
from app.services.opportunity_store import (
    ENTRY_STEP,
    ClosedWindows,
    Evidence,
    assess_proposal,
    latest_publication,
)
from app.services.paper_account import (
    append_event,
    check_ledger,
    equity_mark,
    fund_wallet,
    holdings,
    load_wallet,
    save_wallet,
)
from app.services.paper_execution import (
    BidObservation,
    BookSnapshot,
    Execution,
    ExitContext,
    PaperPosition,
    Wallet,
    allocate_execution,
    combined_residual,
    evaluate_exit,
    match_buy,
    sell_size,
)
from app.services.risk_engine import RISK_CONTEXT, ZERO, Decision, Regime, RiskModel
from app.services.risk_filters import SpotRules
from app.services.risk_market import PairEvidence
from app.services.risk_store import RiskStatus, publish_risk_transitions, risk_status
from app.services.strategy_analysis import State, Strategy, rank_key
from app.services.strategy_indicators import close_boundary
from app.services.trading import Environment, OperationMode, set_trading_environment
from app.services.trading_modes import (
    PAPER_API_LEASE,
    TERMINAL_ORDERS,
    TradingModeState,
    read_mode_state,
)
from pydantic import Field
from sqlalchemy import and_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection


@dataclass(frozen=True, slots=True)
class Candidate:
    signal_id: int
    strategy_id: int
    instrument_id: int
    plan_id: int
    symbol: str
    evidence: Evidence
    identity: str
    snapshot_id: int
    pair: PairEvidence | None

    @property
    def key(self) -> str:
        cutoff = epoch_ms(self.evidence.cutoff)
        return f"entry:{self.instrument_id}:{self.strategy_id}:{cutoff}"

    @property
    def expiry(self) -> datetime:
        return utc_from_ms(epoch_ms(self.evidence.cutoff) + ENTRY_STEP)

    def assess(self, status: RiskStatus, now: datetime) -> Decision:
        return assess_proposal(
            status,
            str(self.signal_id),
            self.symbol,
            self.identity,
            self.snapshot_id,
            State.READY,
            self.evidence,
            self.pair,
            now,
        )

    def setup(self) -> Decimal:
        check_key = {
            Strategy.BREAKOUT: "breakout level",
            Strategy.TREND: "15m EMA20",
            Strategy.REVERSION: "15m lower band",
        }[self.evidence.decision.strategy]
        for check in self.evidence.decision.checks:
            if check.code == "trigger":
                value = check.values.get(check_key)
                if isinstance(value, (str, Decimal)):
                    return Decimal(value)
        raise ValueError("Paper entry has no stored setup reference")


class ApprovalTerms(RiskModel):
    policy_revision: int
    quantity: Decimal | None = None
    max_spend: Decimal | None = None
    limit: Decimal | None = None
    stop: Decimal | None = None
    target: Decimal | None = None
    fee_bps: Decimal | None = None
    slippage_bps: Decimal | None = None
    reasons: tuple[str, ...] = ()

    @classmethod
    def for_decision(cls, decision: Decision, fee_bps: Decimal) -> "ApprovalTerms":
        size = decision.sizing
        return cls(
            policy_revision=decision.policy_revision,
            quantity=size.quantity if size else None,
            max_spend=size.buy_cost if size else None,
            limit=size.entry_limit if size else None,
            stop=size.stop if size else None,
            target=size.target if size else None,
            fee_bps=fee_bps if size else None,
            slippage_bps=size.slippage_bps if size else None,
            reasons=tuple(reason.code for reason in decision.reasons),
        )

    def covers(self, current: "ApprovalTerms") -> bool:
        return (
            self.policy_revision == current.policy_revision
            and self.stop == current.stop
            and self.target == current.target
            and self.fee_bps == current.fee_bps
            and self.slippage_bps == current.slippage_bps
            and self.quantity is not None
            and current.quantity is not None
            and self.max_spend is not None
            and current.max_spend is not None
            and self.limit is not None
            and current.limit is not None
            and self.quantity >= current.quantity
            and self.max_spend >= current.max_spend
            and self.limit >= current.limit
        )


class ApprovalView(RiskModel):
    signal_id: str
    symbol: str
    strategy: Strategy
    revision: int
    expires_at: datetime
    terms: ApprovalTerms


class JournalItem(RiskModel):
    id: str
    kind: str
    at: datetime
    operation_mode: OperationMode
    net_pnl: Decimal | None
    details: dict


class PositionView(RiskModel):
    id: str
    position: PaperPosition
    mark_value_usdt: Decimal | None
    net_unrealized: Decimal | None


class WalletView(Wallet):
    reconciled: bool
    net_realized: Decimal
    holdings_value_usdt: Decimal | None
    estimated_total_usdt: Decimal | None
    estimated_total_php: Decimal | None
    estimated_net_pnl_usdt: Decimal | None
    estimated_net_pnl_php: Decimal | None


class PaperStatus(RiskModel):
    environment: Environment
    mode_revision: datetime
    server_time: datetime
    wallet: WalletView | None = None
    approvals: list[ApprovalView] = Field(default_factory=list)
    positions: list[PositionView] = Field(default_factory=list)
    journal: list[JournalItem] = Field(default_factory=list)


async def candidates(
    db: AsyncConnection, mode: TradingModeState, now: datetime
) -> list[Candidate]:
    tenure = await lease_tenure(db, WORKER_LOCK)
    if tenure is None:
        return []
    publication = await latest_publication(db)
    worker = (await db.execute(select(market_worker_status))).one_or_none()
    if (
        publication is None
        or worker is None
        or worker.snapshot_id is None
        or worker.connection != "connected"
        or not worker.updated_at <= now < worker.updated_at + WORKER_STALE_AFTER
    ):
        return []
    cutoff = close_boundary(epoch_ms(now), "15m")
    identity = publication.identity(cutoff, mode)
    rows = await db.execute(
        select(
            signals.c.id.label("signal_id"),
            signals.c.strategy_version_id,
            signals.c.instrument_id,
            signals.c.details,
            trade_plans.c.id.label("plan_id"),
            market_instruments.c.symbol,
            market_pair_status.c.risk_evidence,
        )
        .join(
            trade_plans,
            and_(
                trade_plans.c.environment == signals.c.environment,
                trade_plans.c.signal_id == signals.c.id,
            ),
        )
        .join(market_instruments, market_instruments.c.id == signals.c.instrument_id)
        .join(
            market_pair_status,
            and_(
                market_pair_status.c.instrument_id == signals.c.instrument_id,
                market_pair_status.c.utc_date == publication.day,
            ),
        )
        .where(
            signals.c.environment == Environment.PAPER,
            signals.c.evaluation_identity == identity,
            signals.c.state == State.READY,
            signals.c.operation_mode == mode.operation_mode,
            market_instruments.c.symbol.in_(
                [pair.symbol for pair in publication.pairs]
            ),
            market_pair_status.c.reason.is_(None),
            market_pair_status.c.observed_at > now - PAIR_STALE_AFTER,
            market_pair_status.c.observed_at <= now,
        )
        .limit(180)
    )
    result = []
    for row in rows:
        evidence = Evidence.model_validate(row.details)
        if (
            evidence.cutoff != utc_from_ms(cutoff)
            or evidence.evaluated_at != worker.updated_at
            or not evidence.evaluated_at <= now < evidence.valid_until
            or evidence.decision.state != State.READY
            or evidence.decision.score is None
        ):
            continue
        pair = (
            PairEvidence.model_validate(row.risk_evidence)
            if row.risk_evidence
            else None
        )
        if pair is None or pair.writer_tenure != tenure:
            continue
        result.append(
            Candidate(
                row.signal_id,
                row.strategy_version_id,
                row.instrument_id,
                row.plan_id,
                row.symbol,
                evidence,
                identity,
                worker.snapshot_id,
                pair,
            )
        )
    return sorted(
        result,
        key=lambda item: rank_key(
            item.evidence.decision.score or ZERO,
            item.symbol,
            item.evidence.decision.strategy,
        ),
    )


async def consumed(db: AsyncConnection, identity: str) -> bool:
    return bool(
        await db.scalar(
            select(paper_journal.c.id).where(
                paper_journal.c.environment == Environment.PAPER,
                paper_journal.c.identity == identity,
            )
        )
    )


async def save_approvals(
    db: AsyncConnection,
    mode: TradingModeState,
    now: datetime,
    ready: list[Candidate],
    status: RiskStatus,
) -> None:
    eligible = [item for item in ready if not await consumed(db, item.key)]
    await db.execute(
        paper_approvals.update()
        .where(
            paper_approvals.c.environment == Environment.PAPER,
            paper_approvals.c.state == "pending",
            paper_approvals.c.signal_id.not_in([item.signal_id for item in eligible]),
        )
        .values(state="expired", revision=paper_approvals.c.revision + 1)
    )
    for item in eligible:
        decision = item.assess(status, now)
        terms = ApprovalTerms.for_decision(decision, status.policy.fee_bps)
        prior = (
            await db.execute(
                select(paper_approvals.c.state, paper_approvals.c.terms).where(
                    paper_approvals.c.environment == Environment.PAPER,
                    paper_approvals.c.signal_id == item.signal_id,
                )
            )
        ).one_or_none()
        if prior is not None and prior.state in ("approved", "rejected"):
            continue
        if prior is not None and prior.state == "pending":
            previous = ApprovalTerms.model_validate(prior.terms)
            if previous == terms or previous.covers(terms):
                continue
        change = insert(paper_approvals).values(
            environment=Environment.PAPER,
            signal_id=item.signal_id,
            mode_revision=mode.revision,
            revision=1,
            state="pending",
            expires_at=item.expiry,
            terms=terms.model_dump(mode="json"),
        )
        await db.execute(
            change.on_conflict_do_update(
                index_elements=[
                    paper_approvals.c.environment,
                    paper_approvals.c.signal_id,
                ],
                set_={
                    "revision": paper_approvals.c.revision + 1,
                    "state": "pending",
                    "expires_at": change.excluded.expires_at,
                    "terms": change.excluded.terms,
                },
            )
        )


async def store_fills(
    db: AsyncConnection, order_id: int, execution: Execution, now: datetime
) -> list[int]:
    if execution.fills:
        result = await db.execute(
            fills.insert().returning(fills.c.id, sort_by_parameter_order=True),
            [
                {
                    "environment": Environment.PAPER,
                    "order_id": order_id,
                    "quantity": fill.quantity,
                    "price": fill.price,
                    "fee_amount": fill.fee,
                    "fee_asset": "USDT",
                    "executed_at": now,
                }
                for fill in execution.fills
            ],
        )
        return list(result.scalars())
    return []


async def execute_buy(
    db: AsyncConnection,
    mode: TradingModeState,
    clock: Callable[[], datetime],
    item: Candidate,
    status: RiskStatus,
    decision: Decision,
    actor: int | None = None,
    correlation: UUID | None = None,
    *,
    api_tenure: str | None = None,
    feed_current: Callable[[], bool] | None = None,
) -> bool:
    size = decision.sizing
    pair = item.pair
    if (
        mode.environment != Environment.PAPER
        or decision.environment != Environment.PAPER
        or decision.proposal_id != str(item.signal_id)
        or not decision.approved
        or not status.paper_integrity
        or size is None
        or pair is None
        or await consumed(db, item.key)
    ):
        return False
    assert status.policy.opening_usdt is not None
    saved = await load_wallet(db)
    if saved and not await check_ledger(db, saved[1]):
        await record_ledger_mismatch(db, mode, clock(), saved[0])
        return False
    automated = mode.operation_mode == OperationMode.AUTOMATED
    keys = (WORKER_LOCK, PAPER_API_LEASE) if automated else (WORKER_LOCK,)
    tenures = await lease_tenures(db, keys)
    now = clock()
    if (
        not decision.evaluated_at <= now < decision.expires_at
        or pair.writer_tenure is None
        or tenures.get(WORKER_LOCK) != pair.writer_tenure
        or (feed_current is not None and not feed_current())
        or (
            automated
            and (api_tenure is None or tenures.get(PAPER_API_LEASE) != api_tenure)
        )
    ):
        return False
    book, rules = pair.execution_book, pair.rules
    execution = match_buy(
        size, book, rules, status.policy.fee_bps, status.policy.slippage_bps, now
    )
    wallet = (
        saved[1]
        if saved
        else await fund_wallet(
            db,
            mode,
            now,
            status.policy.opening_usdt,
            status.funding_fx,
            "funding:opening",
        )
    )
    protection_failure = None
    with localcontext(RISK_CONTEXT):
        if execution.gross + execution.fees > min(wallet.free, size.buy_cost):
            execution = Execution(
                requested=size.quantity, reason="paper_cost_exceeds_risk_limit"
            )
        position_id = None
        if execution.fills:
            position = PaperPosition.opened(
                now,
                item.symbol,
                item.evidence.decision.strategy,
                item.setup(),
                size,
                execution,
            )
            if book and book.bid:
                position = position.model_copy(
                    update={"mark": book.bid, "mark_at": book.observed_at}
                )
                if rules is not None:
                    _, protection_failure = sell_size(position, book.bid, rules, now)
            if protection_failure:
                position = position.model_copy(update={"health": protection_failure})
            position_id = await db.scalar(
                positions.insert()
                .values(
                    environment=Environment.PAPER,
                    instrument_id=item.instrument_id,
                    trade_plan_id=item.plan_id,
                    operation_mode=mode.operation_mode,
                    quantity=position.quantity,
                    average_entry_price=position.average_entry,
                )
                .returning(positions.c.id)
            )
            await db.execute(
                paper_positions.insert().values(
                    environment=Environment.PAPER,
                    position_id=position_id,
                    active=True,
                    details=position.model_dump(mode="json"),
                )
            )
            await save_wallet(db, wallet.buy(execution))
    order_id = await db.scalar(
        orders.insert()
        .values(
            environment=Environment.PAPER,
            instrument_id=item.instrument_id,
            trade_plan_id=item.plan_id,
            position_id=position_id,
            operation_mode=mode.operation_mode,
            side="buy",
            state=execution.state,
            quantity=size.quantity,
            limit_price=size.entry_limit,
        )
        .returning(orders.c.id)
    )
    assert order_id is not None
    await store_fills(db, order_id, execution, now)
    await append_event(
        db,
        mode,
        now,
        item.key,
        "paper_buy_approved" if actor is not None else "paper_buy_automated",
        {
            "order_id": str(order_id),
            "position_id": str(position_id) if position_id else None,
            "signal_id": str(item.signal_id),
            "symbol": item.symbol,
            "strategy_version": str(item.strategy_id),
            "strategy": item.evidence.decision.strategy,
            "state": execution.state,
            "execution": execution.model_dump(mode="json"),
            "risk": decision.model_dump(mode="json"),
            "market": status.market.model_dump(mode="json"),
            "proposal_evidence": item.evidence.model_dump(mode="json"),
            "book": book.model_dump(mode="json") if book else None,
            "rules": rules.model_dump(mode="json") if rules else None,
            "protection_active": position_id is not None and protection_failure is None,
        },
        actor=actor,
        correlation=correlation,
        outcome=execution.state,
    )
    if protection_failure:
        await append_event(
            db,
            mode,
            now,
            f"protection:{position_id}:opening",
            "paper_protection_unavailable",
            {"symbol": item.symbol, "reason": protection_failure},
        )
    return True


async def decide_approval(
    db: AsyncConnection,
    mode: TradingModeState,
    clock: Callable[[], datetime],
    signal_id: int,
    revision: int,
    expected_mode: datetime,
    approve: bool,
    actor: int,
    correlation: UUID,
) -> str | None:
    now = clock()
    if (
        mode.environment != Environment.PAPER
        or mode.operation_mode != OperationMode.MANUAL
    ):
        return "paper_manual_required"
    if mode.revision != expected_mode:
        return "paper_mode_changed"
    await set_trading_environment(db, Environment.PAPER)
    query = (
        paper_approvals.c.environment == Environment.PAPER,
        paper_approvals.c.signal_id == signal_id,
    )
    prior = (await db.execute(select(paper_approvals).where(*query))).one_or_none()
    if prior and prior.state == ("approved" if approve else "rejected"):
        return None
    if (
        prior is None
        or prior.state != "pending"
        or prior.mode_revision != mode.revision
        or prior.revision != revision
        or now >= prior.expires_at
    ):
        return "paper_approval_changed"
    if approve and not await lock_paper_publication(db):
        return "paper_approval_refreshing"
    item = next(
        (
            item
            for item in await candidates(db, mode, now)
            if item.signal_id == signal_id
        ),
        None,
    )
    if item is None or await consumed(db, item.key):
        return "paper_approval_expired"
    if approve:
        status = await risk_status(db, mode, now, for_write=True)
        decision = item.assess(status, now)
        current = ApprovalTerms.for_decision(decision, status.policy.fee_bps)
        previous = ApprovalTerms.model_validate(prior.terms)
        if not decision.approved or not previous.covers(current):
            await db.execute(
                paper_approvals.update()
                .where(*query)
                .values(
                    terms=current.model_dump(mode="json"), revision=prior.revision + 1
                )
            )
            await append_event(
                db,
                mode,
                now,
                f"approval-denied:{signal_id}:{correlation}",
                "paper_risk_denied"
                if not decision.approved
                else "paper_approval_repriced",
                {
                    "signal_id": str(signal_id),
                    "symbol": item.symbol,
                    "risk": decision.model_dump(mode="json"),
                },
                actor=actor,
                correlation=correlation,
                outcome="denied",
            )
            return (
                "paper_risk_denied"
                if not decision.approved
                else "paper_approval_changed"
            )
        if not await execute_buy(
            db, mode, clock, item, status, decision, actor, correlation
        ):
            return "paper_approval_expired"
    else:
        await append_event(
            db,
            mode,
            now,
            item.key,
            "paper_buy_rejected",
            {
                "signal_id": str(signal_id),
                "symbol": item.symbol,
                "strategy": item.evidence.decision.strategy,
            },
            actor=actor,
            correlation=correlation,
            outcome="rejected",
        )
    await db.execute(
        paper_approvals.update()
        .where(*query)
        .values(
            state="approved" if approve else "rejected", revision=prior.revision + 1
        )
    )
    return None


def position_context(windows: dict, now: datetime, market_normal: bool) -> ExitContext:
    entry = windows.get("15m")
    trend = windows.get("4h")
    bullish = None
    if trend:
        latest = trend.points[-1]
        bullish = (
            latest.ema50 is not None
            and latest.candle.close > latest.ema20 > latest.ema50
            and latest.ema20 > trend.points[-4].ema20
        )
    closed_at = utc_from_ms(entry.close_ms) if entry else None
    candle = entry.points[-1].candle if entry and closed_at <= now else None
    return ExitContext(
        candle_closed_at=closed_at if candle else None,
        candle_close=candle.close if candle else None,
        bullish_trend=bullish,
        buying_pressure=(
            candle.close > candle.open
            and 2 * candle.taker_buy_quote > candle.quote_volume
            if candle is not None
            and candle.taker_buy_quote is not None
            and candle.quote_volume > 0
            else None
        ),
        market_normal=market_normal,
    )


async def check_exit_candles(
    db: AsyncConnection, instrument_id: int, position: PaperPosition, cutoff: int
) -> tuple[datetime | None, datetime | None]:
    checked = position.checked_candle_at
    opened = close_boundary(epoch_ms(position.opened_at), "15m")
    expected = max(opened, epoch_ms(checked)) if checked else opened
    if expected >= cutoff or position.exit_pending or position.dust:
        return checked, None
    rows = await db.execute(
        select(market_candles.c.opened_at, market_candles.c.close)
        .where(
            market_candles.c.instrument_id == instrument_id,
            market_candles.c.interval == "15m",
            market_candles.c.opened_at >= utc_from_ms(expected),
            market_candles.c.opened_at < utc_from_ms(cutoff),
        )
        .order_by(market_candles.c.opened_at)
        .limit(100)
    )
    for row in rows:
        if epoch_ms(row.opened_at) != expected:
            break
        expected += ENTRY_STEP
        checked = utc_from_ms(expected)
        if row.close < position.setup:
            return checked, checked
    return checked, None


async def record_ledger_mismatch(
    db: AsyncConnection, mode: TradingModeState, now: datetime, revision: int
) -> None:
    await append_event(
        db,
        mode,
        now,
        f"reconciliation:{revision}",
        "paper_reconciliation_required",
        {"reason": "paper_ledger_mismatch"},
        outcome="denied",
    )


async def update_holding(
    db: AsyncConnection,
    position_id: int,
    previous: PaperPosition,
    position: PaperPosition,
    now: datetime,
) -> None:
    active = position.quantity > 0 and position.dust is None
    if position != previous:
        await db.execute(
            paper_positions.update()
            .where(
                paper_positions.c.environment == Environment.PAPER,
                paper_positions.c.position_id == position_id,
            )
            .values(details=position.model_dump(mode="json"), active=active)
        )
    if position.quantity != previous.quantity or bool(position.dust) != bool(
        previous.dust
    ):
        await db.execute(
            positions.update()
            .where(
                positions.c.environment == Environment.PAPER,
                positions.c.id == position_id,
            )
            .values(quantity=position.quantity, closed_at=None if active else now)
        )


def sale_unavailable(
    position: PaperPosition,
    book: BookSnapshot,
    rules: SpotRules,
    now: datetime,
    feed_current: Callable[[], bool] | None,
) -> str | None:
    if (
        (feed_current is not None and not feed_current())
        or not book.fresh(now)
        or book.bid is None
    ):
        return "paper_exit_quote_unavailable"
    with localcontext(RISK_CONTEXT):
        _, failure = sell_size(position, book.bid, rules, now)
    return failure


async def sell_residual_group(
    db: AsyncConnection,
    mode: TradingModeState,
    instrument_id: int,
    group: list[tuple[int, PaperPosition]],
    pair: PairEvidence | None,
    status: RiskStatus,
    settings: MarketSettings,
    clock: Callable[[], datetime],
    wallet: Wallet,
    wallet_revision: int,
    feed_current: Callable[[], bool] | None,
) -> tuple[Wallet, list[PaperPosition]]:
    states = [state for _, state in group]
    if feed_current is not None and not feed_current():
        return wallet, states
    now = clock()
    book = pair.execution_book if pair else None
    rules = pair.rules if pair else None
    combined = combined_residual(states)
    action = evaluate_exit(
        combined,
        book,
        rules,
        ExitContext(),
        now,
        fee_bps=status.policy.fee_bps,
        slippage_bps=status.policy.slippage_bps,
        min_depth=settings.min_depth,
        max_spread=settings.max_spread_bps,
        extensions=False,
    )
    execution = action.execution
    book = action.book or book
    if book is None:
        return wallet, states
    if action.position.mark_at == book.observed_at:
        states = [
            state.model_copy(
                update={
                    "mark": action.position.mark,
                    "mark_at": action.position.mark_at,
                }
            )
            if state.mark_at is None or state.mark_at < action.position.mark_at
            else state
            for state in states
        ]
    exit_identity = f"exit-book:{instrument_id}:{book.sequence}"
    if execution is None or await consumed(db, exit_identity):
        for (position_id, old), state in zip(group, states, strict=True):
            await update_holding(db, position_id, old, state, now)
        return wallet, states
    if status.account and status.account.unresolved_entries:
        return wallet, [state for _, state in group]
    if not await check_ledger(db, wallet):
        await record_ledger_mismatch(db, mode, now, wallet_revision)
        return wallet, [state for _, state in group]
    now = clock()
    assert rules is not None
    if sale_unavailable(combined, book, rules, now, feed_current):
        return wallet, [state for _, state in group]
    order_id = await db.scalar(
        orders.insert()
        .values(
            environment=Environment.PAPER,
            instrument_id=instrument_id,
            operation_mode=mode.operation_mode,
            side="sell",
            state=execution.state,
            quantity=execution.requested,
        )
        .returning(orders.c.id)
    )
    assert order_id is not None
    fill_ids = await store_fills(db, order_id, execution, now)
    allocations = allocate_execution(execution, [state.quantity for state in states])
    updated = []
    for (position_id, previous), state, allocated in zip(
        group, states, allocations, strict=True
    ):
        if allocated:
            await db.execute(
                paper_fill_allocations.insert(),
                [
                    {
                        "environment": Environment.PAPER,
                        "fill_id": fill_ids[index],
                        "position_id": position_id,
                        "quantity": fill.quantity,
                        "gross": fill.gross,
                        "fee": fill.fee,
                    }
                    for index, fill in allocated
                ],
            )
            part = Execution(
                requested=state.quantity, fills=tuple(fill for _, fill in allocated)
            )
            state, gross, net = state.sell(part)
            with localcontext(RISK_CONTEXT):
                wallet = wallet.sell(part, gross, net)
            state = state.model_copy(update={"exit_book_sequence": book.sequence})
            await append_event(
                db,
                mode,
                now,
                f"residual-allocation:{order_id}:{position_id}",
                "paper_residual_allocated",
                {
                    "position_id": str(position_id),
                    "order_id": str(order_id),
                    "symbol": state.symbol,
                    "gross_realized": str(gross),
                    "execution": part.model_dump(mode="json"),
                },
                net=net,
            )
        await update_holding(db, position_id, previous, state, now)
        if state.quantity:
            updated.append(state)
    await append_event(
        db,
        mode,
        now,
        exit_identity,
        "paper_residual_exit",
        {
            "order_id": str(order_id),
            "symbol": combined.symbol,
            "positions": [str(position_id) for position_id, _ in group],
            "book": book.model_dump(mode="json"),
            "rules": rules.model_dump(mode="json") if rules else None,
            "execution": execution.model_dump(mode="json"),
        },
        outcome=execution.state,
    )
    return wallet, updated


async def position_cycle(
    db: AsyncConnection,
    mode: TradingModeState,
    status: RiskStatus,
    now: datetime,
    captured_at: datetime,
    clock: Callable[[], datetime],
    settings: MarketSettings,
    pairs: dict[int, PairEvidence],
    windows: ClosedWindows,
    bid_history: dict[int, tuple[BidObservation, ...]],
    feed_current: Callable[[], bool] | None,
) -> tuple[set[int], bool]:
    inventory = await holdings(db)
    if not inventory:
        return set(), False
    saved = await load_wallet(db)
    if saved is None:
        raise ValueError("Paper positions have no reconciled wallet")
    wallet = saved[1]
    cutoff = close_boundary(epoch_ms(now), "15m")
    bars = await windows.read(
        db, list({instrument for _, instrument, _ in inventory}), cutoff
    )
    blocked = set()
    marked = []
    changed = False
    residuals: dict[int, list[tuple[int, PaperPosition]]] = {}
    for position_id, instrument_id, state in inventory:
        if state.dust:
            residuals.setdefault(instrument_id, []).append((position_id, state))
    for position_id, instrument_id, previous in sorted(
        inventory, key=lambda row: (row[2].dust is not None, row[0])
    ):
        if previous.dust and len(residuals[instrument_id]) > 1:
            continue
        pair = pairs.get(instrument_id)
        book = pair.execution_book if pair else None
        rules = pair.rules if pair else None
        bids = bid_history.get(instrument_id, ())
        if book and book.bid and (not bids or book.sequence > bids[-1].sequence):
            bids = (
                *bids,
                BidObservation(
                    sequence=book.sequence, at=book.observed_at, bid=book.bid, book=book
                ),
            )
        checked, failure = await check_exit_candles(db, instrument_id, previous, cutoff)
        evaluated_at = clock()
        normal = (
            status.market.complete
            and status.market.state == Regime.NORMAL
            and status.market.current(evaluated_at)
        )
        context = position_context(bars.get(instrument_id, {}), evaluated_at, normal)
        context = context.model_copy(
            update={
                "checked_candle_at": checked,
                "setup_failure_at": failure,
                "candle_history_checked": True,
                "bids": bids,
            }
        )
        if feed_current is not None and not feed_current():
            book = rules = None
        action = evaluate_exit(
            previous,
            book,
            rules,
            context,
            evaluated_at,
            fee_bps=status.policy.fee_bps,
            slippage_bps=status.policy.slippage_bps,
            min_depth=settings.min_depth,
            max_spread=settings.max_spread_bps,
            extensions=status.policy.paper_extensions,
            captured_at=captured_at,
        )
        position = action.position
        if action.reason.startswith("paper_emergency_"):
            blocked.add(instrument_id)
        execution = action.execution
        book = action.book or book
        exit_identity = f"exit-book:{instrument_id}:{book.sequence}" if book else None
        if (
            execution is not None
            and exit_identity
            and await consumed(db, exit_identity)
        ):
            action = action.model_copy(
                update={"reason": "paper_waiting_for_book", "execution": None}
            )
            execution = None
        order_id = None
        net = None
        gross = None
        submitted_at = now
        if execution is not None:
            pending = await db.scalar(
                select(orders.c.id)
                .where(
                    orders.c.environment == Environment.PAPER,
                    orders.c.position_id == position_id,
                    orders.c.state.not_in(TERMINAL_ORDERS),
                )
                .limit(1)
            )
            if pending is not None:
                action = action.model_copy(
                    update={
                        "reason": "paper_exit_reconciliation_required",
                        "execution": None,
                    }
                )
                position = position.model_copy(
                    update={"exit_book_sequence": previous.exit_book_sequence}
                )
                execution = None
        if execution is not None:
            if not await check_ledger(db, wallet):
                await record_ledger_mismatch(db, mode, now, saved[0])
                return {instrument for _, instrument, _ in inventory}, changed
            submitted_at = clock()
            assert book is not None and rules is not None
            failure = sale_unavailable(
                position, book, rules, submitted_at, feed_current
            )
            if failure is not None:
                position = position.model_copy(
                    update={
                        "exit_book_sequence": previous.exit_book_sequence,
                        "mark": previous.mark,
                        "mark_at": previous.mark_at,
                    }
                )
                action = action.model_copy(
                    update={
                        "reason": "paper_emergency_exit_unavailable"
                        if action.reason == "paper_emergency_exit"
                        else failure,
                        "execution": None,
                        "failure": failure,
                    }
                )
                execution = None
        if execution is not None:
            order_id = await db.scalar(
                orders.insert()
                .values(
                    environment=Environment.PAPER,
                    instrument_id=instrument_id,
                    position_id=position_id,
                    operation_mode=mode.operation_mode,
                    side="sell",
                    state=execution.state,
                    quantity=execution.requested,
                )
                .returning(orders.c.id)
            )
            assert order_id is not None
            await store_fills(db, order_id, execution, submitted_at)
            if execution.fills:
                position, gross, net = position.sell(execution)
                with localcontext(RISK_CONTEXT):
                    wallet = wallet.sell(execution, gross, net)
                if position.quantity and book and book.bid and rules:
                    with localcontext(RISK_CONTEXT):
                        _, why = sell_size(position, book.bid, rules, submitted_at)
                    position = position.model_copy(
                        update={
                            "dust": (
                                why
                                if why in ("exchange_min_notional", "exchange_lot_size")
                                else "paper_residual_sale_pending"
                                if previous.dust
                                else None
                            )
                        }
                    )
        active = position.quantity > 0 and position.dust is None
        health = action.reason
        if health in (
            "paper_hold",
            "paper_waiting_for_book",
            "paper_stop_tightened",
            "paper_target_extended",
        ):
            health = None
        unavailable = None
        if active and not health and book and book.fresh(now) and book.bid and rules:
            with localcontext(RISK_CONTEXT):
                _, unavailable = sell_size(position, book.bid, rules, now)
            if unavailable:
                health = unavailable
        if previous.health != health:
            position = position.model_copy(update={"health": health})
        await update_holding(db, position_id, previous, position, submitted_at)
        changed = changed or position != previous
        if position.quantity:
            marked.append(position)
        if (
            execution is not None
            or action.reason in ("paper_stop_tightened", "paper_target_extended")
            or (health is not None and health != previous.health)
        ):
            await append_event(
                db,
                mode,
                submitted_at,
                exit_identity
                if order_id and exit_identity
                else (f"exit:{position_id}:{now.isoformat()}:{action.reason}"),
                "paper_protection_unavailable" if unavailable else action.reason,
                {
                    "order_id": str(order_id) if order_id else None,
                    "position_id": str(position_id),
                    "symbol": position.symbol,
                    "position": position.model_dump(mode="json"),
                    "context": context.model_dump(mode="json", exclude={"bids"}),
                    "market": status.market.model_dump(mode="json"),
                    "book": book.model_dump(mode="json") if book else None,
                    "rules": rules.model_dump(mode="json") if rules else None,
                    "execution": execution.model_dump(mode="json")
                    if execution
                    else None,
                    "gross_realized": str(gross) if gross is not None else None,
                    "extension_checks": action.missing,
                    "reason": action.failure or unavailable,
                    "policy_revision": status.policy_revision,
                    "fees_bps": str(status.policy.fee_bps),
                    "slippage_bps": str(status.policy.slippage_bps),
                },
                net=net,
                outcome=execution.state if execution else "success",
            )
    for instrument_id, group in residuals.items():
        if len(group) > 1:
            wallet, updated = await sell_residual_group(
                db,
                mode,
                instrument_id,
                group,
                pairs.get(instrument_id),
                status,
                settings,
                clock,
                wallet,
                saved[0],
                feed_current,
            )
            changed = changed or updated != [state for _, state in group]
            marked.extend(updated)
    with localcontext(RISK_CONTEXT):
        equity, complete = equity_mark(wallet, marked, now, status.policy)
        high = equity - (wallet.funded - wallet.opening)
        if complete and high > wallet.high_water:
            wallet = wallet.model_copy(update={"high_water": high})
    if wallet != saved[1]:
        await save_wallet(db, wallet)
    return blocked, changed


async def paper_cycle(
    db: AsyncConnection,
    clock: Callable[[], datetime],
    settings: MarketSettings,
    pairs: dict[int, PairEvidence],
    windows: ClosedWindows,
    bid_history: dict[int, tuple[BidObservation, ...]],
    *,
    captured_at: datetime,
    recover: bool = False,
    feed_current: Callable[[], bool] | None = None,
) -> bool:
    mode = await read_mode_state(db, for_write=True)
    if mode.environment != Environment.PAPER:
        return False
    now = clock()
    status = await risk_status(db, mode, now, for_write=True)
    saved = await load_wallet(db) if recover or not status.paper_integrity else None
    if not status.paper_integrity or (
        saved is not None and not await check_ledger(db, saved[1])
    ):
        if saved is not None:
            await record_ledger_mismatch(db, mode, now, saved[0])
        await save_approvals(db, mode, now, [], status)
        return False
    blocked, changed = await position_cycle(
        db,
        mode,
        status,
        now,
        captured_at,
        clock,
        settings,
        pairs,
        windows,
        bid_history,
        feed_current,
    )
    if changed:
        status = await risk_status(db, mode, now, for_write=True)
        await publish_risk_transitions(db, mode, status)
    if feed_current is not None and not feed_current():
        return False
    ready = [
        item
        for item in await candidates(db, mode, now)
        if item.instrument_id not in blocked
    ]
    if mode.operation_mode == OperationMode.MANUAL:
        await save_approvals(db, mode, now, ready, status)
        return True
    await save_approvals(db, mode, now, [], status)
    if status.reasons:
        return True
    api_tenure = await lease_tenure(db, PAPER_API_LEASE)
    if api_tenure is None:
        return True
    for item in ready:
        decision = item.assess(status, now)
        if decision.approved and await execute_buy(
            db,
            mode,
            clock,
            item,
            status,
            decision,
            api_tenure=api_tenure,
            feed_current=feed_current,
        ):
            break
    return True


async def read_paper_status(
    db: AsyncConnection, mode: TradingModeState, now: datetime
) -> PaperStatus:
    if mode.environment != Environment.PAPER:
        return PaperStatus(
            environment=mode.environment, mode_revision=mode.revision, server_time=now
        )
    status = await risk_status(db, mode, now)
    wallet_record = await load_wallet(db)
    wallet = wallet_record[1] if wallet_record else None
    approval_views = []
    if mode.operation_mode == OperationMode.MANUAL:
        ready = {item.signal_id: item for item in await candidates(db, mode, now)}
        if ready:
            rows = await db.execute(
                select(paper_approvals).where(
                    paper_approvals.c.environment == Environment.PAPER,
                    paper_approvals.c.mode_revision == mode.revision,
                    paper_approvals.c.signal_id.in_(list(ready)),
                    paper_approvals.c.state == "pending",
                    now < paper_approvals.c.expires_at,
                )
            )
            for row in rows:
                item = ready[row.signal_id]
                approval_views.append(
                    ApprovalView(
                        signal_id=str(row.signal_id),
                        symbol=item.symbol,
                        strategy=item.evidence.decision.strategy,
                        revision=row.revision,
                        expires_at=row.expires_at,
                        terms=ApprovalTerms.model_validate(row.terms),
                    )
                )
    states = []
    for position_id, _, position in await holdings(db):
        unrealized = None
        mark_value = None
        if (
            wallet
            and position.mark
            and position.mark_at
            and 0 <= (now - position.mark_at).total_seconds() < 30
        ):
            with localcontext(RISK_CONTEXT):
                value, _ = equity_mark(wallet, [position], now, status.policy)
                mark_value = position.quantity * position.mark
                unrealized = value - wallet.free - wallet.reserved - position.basis
        states.append(
            PositionView(
                id=str(position_id),
                position=position,
                mark_value_usdt=mark_value,
                net_unrealized=unrealized,
            )
        )
    events = await db.execute(
        select(paper_journal)
        .where(paper_journal.c.environment == Environment.PAPER)
        .order_by(paper_journal.c.id.desc())
        .limit(100)
    )
    view = None
    if wallet:
        with localcontext(RISK_CONTEXT):
            holdings_value = estimated_usdt = estimated_php = None
            net_pnl_usdt = net_pnl_php = None
            marks = [state.mark_value_usdt for state in states]
            if status.paper_integrity and None not in marks:
                holdings_value = sum((mark for mark in marks if mark is not None), ZERO)
                estimated_usdt = wallet.free + wallet.reserved + holdings_value
                if status.account is not None:
                    net_pnl_usdt = status.account.equity - wallet.funded
                if status.fx_current and status.policy.fx is not None:
                    fx_rate = status.policy.fx.php_per_usdt
                    estimated_php = (estimated_usdt * fx_rate).quantize(Decimal(".01"))
                    if net_pnl_usdt is not None:
                        net_pnl_php = (net_pnl_usdt * fx_rate).quantize(Decimal(".01"))
            view = WalletView(
                **wallet.model_dump(),
                reconciled=bool(status.account and status.account.reconciled),
                net_realized=wallet.gains - wallet.losses,
                holdings_value_usdt=holdings_value,
                estimated_total_usdt=estimated_usdt,
                estimated_total_php=estimated_php,
                estimated_net_pnl_usdt=net_pnl_usdt,
                estimated_net_pnl_php=net_pnl_php,
            )
    return PaperStatus(
        environment=mode.environment,
        mode_revision=mode.revision,
        server_time=now,
        wallet=view,
        approvals=approval_views,
        positions=states,
        journal=[
            JournalItem(
                id=str(event.id),
                kind=event.kind,
                at=event.created_at,
                operation_mode=event.operation_mode,
                net_pnl=event.net_pnl,
                details={
                    key: value
                    for key, value in event.details.items()
                    if key
                    not in (
                        "book",
                        "rules",
                        "risk",
                        "market",
                        "position",
                        "proposal_evidence",
                    )
                },
            )
            for event in events
        ],
    )
