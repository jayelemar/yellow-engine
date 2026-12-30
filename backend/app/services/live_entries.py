"""Owner-authorized Live entry and durable send boundary."""

from asyncio import gather
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from app.models.schema import live_orders, live_proposals, live_trades
from app.services.auth import AuthService
from app.services.binance_spot import (
    Commissions,
    SpotAccount,
    SpotClient,
    SpotOrder,
    SpotRejected,
    SpotUnavailable,
)
from app.services.live_account import LiveSnapshot, record_live_event
from app.services.live_ledger import LiveIntent
from app.services.live_market import LiveMarket, market_evidence
from app.services.live_store import (
    Offer,
    active_trade,
    bound_scope,
    save_offer,
    store_trade,
    utc_now,
)
from app.services.market_store import lock_paper_publication
from app.services.paper_store import ApprovalTerms, Candidate, candidates
from app.services.risk_engine import BPS, Decision, Protection, assess_protection
from app.services.risk_market import PairEvidence
from app.services.risk_store import record_loss_window_recovery, risk_status
from app.services.trading import Environment, OperationMode, set_trading_environment
from app.services.trading_modes import TradingModeState, read_mode_state
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine


class LiveDenial(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.audited = False


@dataclass(frozen=True, slots=True)
class EntryEvidence:
    account: SpotAccount
    market: LiveMarket
    open_orders: tuple[SpotOrder, ...]
    commissions: Commissions


@dataclass(frozen=True, slots=True)
class EntryAssessment:
    decision: Decision
    terms: ApprovalTerms
    recovered_protection: Protection | None


def manual(mode: TradingModeState) -> bool:
    return (
        mode.environment == Environment.LIVE
        and mode.operation_mode == OperationMode.MANUAL
    )


async def current_candidate(
    db: AsyncConnection, mode: TradingModeState, now: datetime, signal_id: int
) -> Candidate:
    if not manual(mode):
        raise LiveDenial("live_manual_required")
    match = next(
        (
            item
            for item in await candidates(db, mode, now)
            if item.signal_id == signal_id
        ),
        None,
    )
    if match is None:
        raise LiveDenial("live_proposal_expired")
    return match


async def entry_evidence(client: SpotClient, symbol: str) -> EntryEvidence:
    await client.verify_permissions()
    account, market, open_orders, commissions = await gather(
        client.account(),
        market_evidence(client, symbol),
        client.open_orders(),
        client.commissions(symbol),
    )
    if not account.can_trade or commissions.symbol != symbol:
        raise LiveDenial("live_account_trading_unavailable")
    return EntryEvidence(account, market, open_orders, commissions)


async def assess_live(
    db: AsyncConnection,
    mode: TradingModeState,
    scope,
    candidate: Candidate,
    evidence: EntryEvidence,
    now: datetime,
    *,
    for_write: bool,
) -> EntryAssessment:
    state = LiveSnapshot.model_validate(scope.snapshot)
    usdt = evidence.account.balance("USDT")
    base = evidence.account.balance(evidence.market.asset)
    account_busy = await active_trade(db)
    if account_busy or evidence.open_orders:
        raise LiveDenial("live_slot_unavailable")
    if (
        usdt.total != state.expected_usdt
        or usdt.locked
        or any(
            evidence.account.balance(asset).total != expected
            for asset, expected in state.expected_assets.items()
        )
    ):
        raise LiveDenial("live_balances_unreconciled")
    if not evidence.market.permits_entry() or not evidence.market.book.fresh(now):
        raise LiveDenial("live_symbol_unqualified")
    status = await risk_status(db, mode, now, for_write=for_write)
    if status.account is None or not status.account.current(now, mode.environment):
        raise LiveDenial("live_account_unreconciled")
    commissions = evidence.commissions
    fee_in, fee_out = commissions.bps("buyer"), commissions.bps("seller")
    if not (0 <= fee_in < BPS and 0 <= fee_out < BPS):
        raise LiveDenial("live_commissions_unavailable")
    account = status.account.model_copy(
        update={
            "free_usdt": usdt.free,
            "entry_fee_bps": fee_in,
            "exit_fee_bps": fee_out,
            "symbol_exposure": base.total,
            "open_symbol_orders": 0,
            "open_exchange_orders": 0,
            "max_asset_base_quantity": evidence.market.asset_limits.get(
                evidence.market.asset
            ),
            "max_asset_quote_notional": evidence.market.asset_limits.get("USDT"),
        }
    )
    protection = assess_protection(
        now,
        status.policy,
        account,
        status.protection,
        mode.environment,
        clear_elapsed=True,
    )
    market = evidence.market
    live_candidate = Candidate(
        signal_id=candidate.signal_id,
        strategy_id=candidate.strategy_id,
        instrument_id=candidate.instrument_id,
        plan_id=candidate.plan_id,
        symbol=candidate.symbol,
        evidence=candidate.evidence,
        identity=candidate.identity,
        snapshot_id=candidate.snapshot_id,
        pair=PairEvidence(
            book_at=market.book.observed_at,
            bid=market.book.bid,
            ask=market.book.asks[0][0],
            rules=market.rules,
            execution_book=market.book,
        ),
    )
    decision = live_candidate.assess(
        status.model_copy(update={"account": account, "protection": protection}), now
    )
    size = decision.sizing
    if not decision.approved or size is None or size.entry_limit is None:
        raise LiveDenial(
            decision.reasons[0].code if decision.reasons else "live_risk_denied"
        )
    sellable_after_fee = size.quantity * (1 - fee_in / BPS)
    if (
        market.stop_quantity(sellable_after_fee, size.stop, now) is None
        or market.stop_quantity(size.quantity, size.stop, now) is None
    ):
        raise LiveDenial("live_protection_unavailable")
    return EntryAssessment(
        decision,
        ApprovalTerms.for_decision(decision, fee_in),
        protection if protection != status.protection else None,
    )


async def make_offer(
    database: AsyncEngine, client: SpotClient, signal_id: int
) -> Offer:
    async with database.begin() as db:
        mode = await read_mode_state(db)
        await set_trading_environment(db, mode.environment)
        candidate = await current_candidate(db, mode, utc_now(), signal_id)
    evidence = await entry_evidence(client, candidate.symbol)
    async with database.begin() as db:
        current = await read_mode_state(db)
        if mode != current:
            raise LiveDenial("live_mode_changed")
        await set_trading_environment(db, Environment.LIVE)
        candidate = await current_candidate(db, current, utc_now(), signal_id)
        scope = await bound_scope(db, client.target, str(evidence.account.uid))
        assessment = await assess_live(
            db, current, scope, candidate, evidence, utc_now(), for_write=False
        )
        assert assessment.decision.sizing is not None
        return await save_offer(
            db,
            scope,
            current,
            candidate,
            assessment.decision.sizing,
            assessment.terms,
            min(candidate.expiry, utc_now() + timedelta(seconds=30)),
        )


async def submit_once(
    database: AsyncEngine,
    client: SpotClient,
    account_id: str,
    intent: LiveIntent,
    expires_at: datetime,
) -> None:
    outcome = "sent"
    if utc_now() >= expires_at:
        outcome = "unsent"
    else:
        try:
            await client.submit(
                intent.symbol,
                intent.client_id,
                intent.side,
                intent.kind,
                intent.quantity,
                limit=intent.price if intent.kind == "LIMIT" else None,
                stop=intent.price if intent.role == "stop" else None,
            )
        except SpotRejected as error:
            outcome = "retryable_reject" if error.retryable else "rejected"
        except SpotUnavailable:
            outcome = "unresolved"
    async with database.begin() as db:
        await bound_scope(db, client.target, account_id)
        if outcome in {"rejected", "retryable_reject", "unsent"}:
            await db.execute(
                live_orders.update()
                .where(
                    live_orders.c.client_id == intent.client_id,
                    live_orders.c.status == "SUBMITTED",
                )
                .values(status=outcome.upper())
            )
        await record_live_event(
            db,
            "live_order_submission",
            outcome,
            intent.client_id,
            {"symbol": intent.symbol, "role": intent.role},
        )


async def replay_decision(
    db: AsyncConnection, signal_id: int, revision: UUID, approve: bool
) -> UUID | None:
    # The approval and its entry intent are stored together and outlast execution.
    has_entry = (
        select(live_orders.c.client_id)
        .where(
            live_orders.c.target == live_trades.c.target,
            live_orders.c.account == live_trades.c.account,
            live_orders.c.trade_id == live_trades.c.id,
            live_orders.c.role == "entry",
        )
        .exists()
    )
    prior = (
        await db.execute(
            select(live_trades.c.id, has_entry.label("approved")).where(
                live_trades.c.signal_id == signal_id,
                live_trades.c.approval_revision == revision,
            )
        )
    ).one_or_none()
    if prior is None:
        return None
    if prior.approved != approve:
        raise LiveDenial("live_proposal_consumed")
    return prior.id


async def decide_offer(
    database: AsyncEngine,
    client: SpotClient,
    signal_id: int,
    revision: UUID,
    approve: bool,
    auth: AuthService,
    token: str | None,
    owner: int,
    correlation: UUID,
) -> UUID:
    async with database.begin() as db:
        await bound_scope(db, client.target)
        prior = await replay_decision(db, signal_id, revision, approve)
        if prior is not None:
            return prior
        row = (
            await db.execute(
                select(live_proposals.c.terms).where(
                    live_proposals.c.signal_id == signal_id,
                    live_proposals.c.revision == revision,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            raise LiveDenial("live_proposal_changed")
        offer = Offer.model_validate(row)
    evidence = await entry_evidence(client, offer.symbol) if approve else None
    async with database.begin() as db:
        mode = await read_mode_state(db, for_write=True)
        scope = await bound_scope(
            db, client.target, str(evidence.account.uid) if evidence else None
        )
        access = await auth.lock_active_session(db, token)
        if access is None or access.owner_id != owner:
            raise LiveDenial("live_session_changed")
        try:
            now = utc_now()
            prior = await replay_decision(db, signal_id, revision, approve)
            if prior is not None:
                return prior
            actual_revision = await db.scalar(
                select(live_proposals.c.revision).where(
                    live_proposals.c.signal_id == signal_id
                )
            )
            if revision != actual_revision or (
                mode.revision != offer.mode_revision or now >= offer.expires_at
            ):
                raise LiveDenial("live_proposal_changed")
            if approve and not await lock_paper_publication(db):
                raise LiveDenial("live_market_refreshing")
            candidate = await current_candidate(db, mode, now, signal_id)
            existing = await db.scalar(
                select(live_trades.c.id).where(live_trades.c.candidate == candidate.key)
            )
            if existing is not None:
                raise LiveDenial("live_proposal_consumed")
            sizing = offer.sizing
            expires_at = offer.expires_at
            asset, asset_balance = candidate.symbol.removesuffix("USDT"), 0
            recovered_protection = None
            if evidence is not None:
                assessment = await assess_live(
                    db, mode, scope, candidate, evidence, utc_now(), for_write=True
                )
                decision = assessment.decision
                if (
                    not offer.terms.covers(assessment.terms)
                    or not decision.sizing
                    or decision.sizing.stop_loss > offer.sizing.stop_loss
                    or decision.sizing.target_fee > offer.sizing.target_fee
                    or decision.sizing.stop_fee > offer.sizing.stop_fee
                ):
                    raise LiveDenial("live_proposal_repriced")
                sizing = decision.sizing
                expires_at = min(
                    expires_at, decision.expires_at, utc_now() + timedelta(seconds=3)
                )
                asset = evidence.market.asset
                asset_balance = evidence.account.balance(asset).total
                recovered_protection = assessment.recovered_protection
            if not await auth.record_session_activity(db, token, owner):
                raise LiveDenial("live_session_changed")
            if recovered_protection is not None and utc_now() >= expires_at:
                raise LiveDenial("live_proposal_changed")
            trade_id, intent = await store_trade(
                db,
                scope,
                candidate,
                offer,
                sizing,
                asset,
                asset_balance,
                approve=approve,
            )
            if recovered_protection is not None:
                await record_loss_window_recovery(
                    db, mode, recovered_protection, owner, correlation
                )
            await record_live_event(
                db,
                "live_owner_approval",
                "approved" if approve else "rejected",
                str(trade_id),
                {"symbol": candidate.symbol, "signal": str(signal_id)},
                actor=owner,
                correlation=correlation,
            )
        except LiveDenial as error:
            denial = error
            await record_live_event(
                db,
                "live_owner_approval",
                "denied",
                str(signal_id),
                {"reason": str(error)},
                actor=owner,
                correlation=correlation,
            )
            denial.audited = True
        else:
            denial = None
    if denial is not None:
        raise denial
    if intent is not None:
        await submit_once(database, client, scope.account, intent, expires_at)
    return trade_id
