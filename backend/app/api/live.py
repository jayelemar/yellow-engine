"""Owner-only Live Manual status and approval endpoints."""

from collections import defaultdict
from decimal import Decimal, localcontext
from typing import Annotated
from uuid import UUID

from app.api.auth import (
    COOKIE_NAME,
    STORE_ERRORS,
    auth,
    read_owner_json,
    require_browser_origin,
    require_owner,
)
from app.api.trading_modes import mode_service
from app.core.config import settings
from app.db.database import engine
from app.models.schema import live_orders, live_trades
from app.services.auth import SessionAccess
from app.services.binance_spot import SpotClient, SpotUnavailable, Target
from app.services.live_account import (
    ACCOUNT_MAX_AGE,
    LiveSnapshot,
    binding,
    record_live_event,
    set_live_scope,
)
from app.services.live_entries import LiveDenial, decide_offer, make_offer, manual
from app.services.live_ledger import ExchangeEvidence
from app.services.live_recovery import (
    RecoveryAccess,
    confirm_funding,
    funding_increase,
    recover_close,
)
from app.services.live_store import (
    Offer,
    PositionState,
    active_trade,
    utc_now,
)
from app.services.paper_store import candidates
from app.services.risk_engine import RISK_CONTEXT, ZERO, RiskModel
from app.services.trading import Environment, set_trading_environment
from app.services.trading_modes import read_mode_state
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import AwareDatetime, Field, StrictBool
from sqlalchemy import literal_column, select, tuple_

router = APIRouter(prefix="/api/live")
Signal = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,18}$")]
HISTORY_PAGE_SIZE = 12


class ReviewRequest(RiskModel):
    signal_id: Signal


class DecisionRequest(ReviewRequest):
    revision: UUID
    approve: StrictBool


class RecoveryRequest(RiskModel):
    target: Target
    mode_revision: AwareDatetime


class FundingRequest(RecoveryRequest):
    amount_usdt: Annotated[str, Field(pattern=r"^[0-9]{1,20}(\.[0-9]{1,18})?$")]
    confirmed: StrictBool


class ExternalCloseRequest(RecoveryRequest):
    trade_id: UUID
    order_id: Annotated[str, Field(pattern=r"^(0|[1-9][0-9]{0,18})$")]


class LiveCandidate(RiskModel):
    signal_id: str
    symbol: str
    strategy: str


class LiveFillSummary(RiskModel):
    side: str
    price: Decimal
    quantity: Decimal
    fee: Decimal
    fee_asset: str
    executed_ms: int


class TradeSummary(RiskModel):
    id: UUID
    symbol: str
    status: str
    protection: str
    alert: str | None
    quantity: Decimal
    average_entry: Decimal | None
    stop: Decimal | None
    target: Decimal | None
    residual_value: Decimal | None
    extended: bool
    proceeds: Decimal
    realized: Decimal | None
    fills: list[LiveFillSummary]


class LiveStatus(RiskModel):
    target: str
    reason: str | None = None
    available_usdt: Decimal | None = None
    funding_increase_usdt: str | None = None
    candidates: list[LiveCandidate] = Field(default_factory=list)
    trades: list[TradeSummary] = Field(default_factory=list)
    residuals: list[TradeSummary] = Field(default_factory=list)
    next_residual_before: UUID | None = None


def bounded_signal(value: str) -> int:
    identifier = int(value)
    if identifier > 2**63 - 1:
        raise HTTPException(400, "Invalid Live signal.")
    return identifier


def configured_client() -> SpotClient:
    client = SpotClient.configured(settings)
    if client is None:
        raise HTTPException(409, {"code": "live_connection_unconfigured"})
    return client


@router.get("", dependencies=[Depends(require_owner)])
async def status(residual_before: UUID | None = None) -> LiveStatus:
    target = settings.binance_spot_target
    try:
        await mode_service.read()
        async with engine.begin() as db:
            mode = await read_mode_state(db)
            if SpotClient.configured(settings) is None:
                return LiveStatus(target=target, reason="live_connection_unconfigured")
            row = await binding(db)
            if row is None or row.target != target:
                return LiveStatus(target=target, reason="live_account_unreconciled")
            await set_live_scope(db, row.target, row.account)
            snapshot = LiveSnapshot.model_validate(row.snapshot)
            now = utc_now()
            reason = snapshot.reason
            fresh = row.checked_at <= now < row.checked_at + ACCOUNT_MAX_AGE
            if not fresh:
                reason = "live_account_stale"
            elif reason is None and not snapshot.position_valuation_current(now):
                reason = "live_position_valuation_unavailable"
            trade = await active_trade(db)
            increase = funding_increase(snapshot) if fresh and trade is None else None
            funding = format(increase, "f") if increase is not None else None
            paper = mode.environment != Environment.LIVE
            if paper and (
                trade is not None or snapshot.reason != "live_balances_unreconciled"
            ):
                return LiveStatus(
                    target=target,
                    reason="live_manual_required",
                    funding_increase_usdt=funding,
                )
            chosen = []
            if not reason and trade is None and manual(mode):
                consumed = select(live_trades.c.candidate)
                for candidate in await candidates(db, mode, now):
                    recorded = await db.scalar(
                        consumed.where(live_trades.c.candidate == candidate.key)
                    )
                    if recorded is None:
                        chosen.append(
                            LiveCandidate(
                                signal_id=str(candidate.signal_id),
                                symbol=candidate.symbol,
                                strategy=candidate.evidence.decision.strategy.value,
                            )
                        )
                    if len(chosen) >= 8:
                        break
            scope = (
                live_trades.c.target == row.target,
                live_trades.c.account == row.account,
            )
            trade_status = live_trades.c.state[literal_column("'status'")].astext
            is_residual = trade_status == literal_column("'residual'")
            history = []
            if not paper:
                history = (
                    await db.execute(
                        select(live_trades)
                        .where(*scope, ~is_residual)
                        .order_by(
                            live_trades.c.active.desc(),
                            live_trades.c.created_at.desc(),
                            live_trades.c.id.desc(),
                        )
                        .limit(HISTORY_PAGE_SIZE)
                    )
                ).all()
            residual_page = (
                select(live_trades)
                .where(*scope, is_residual)
                .order_by(live_trades.c.created_at.desc(), live_trades.c.id.desc())
                .limit(HISTORY_PAGE_SIZE + 1)
            )
            if residual_before is not None:
                anchor = (
                    await db.execute(
                        select(live_trades.c.created_at, live_trades.c.id).where(
                            *scope, live_trades.c.id == residual_before
                        )
                    )
                ).one_or_none()
                if anchor is None:
                    raise HTTPException(404, "Live residual page is unavailable.")
                residual_page = residual_page.where(
                    tuple_(live_trades.c.created_at, live_trades.c.id)
                    < tuple_(anchor.created_at, anchor.id)
                )
            page = (await db.execute(residual_page)).all()
            residuals = page[:HISTORY_PAGE_SIZE]
            selected = [*history, *residuals]
            fills: dict[UUID, list[LiveFillSummary]] = defaultdict(list)
            if selected:
                evidence = await db.execute(
                    select(live_orders.c.trade_id, live_orders.c.evidence)
                    .where(
                        live_orders.c.target == row.target,
                        live_orders.c.account == row.account,
                        live_orders.c.trade_id.in_([item.id for item in selected]),
                        live_orders.c.evidence != {},
                    )
                    .order_by(live_orders.c.created_at, live_orders.c.client_id)
                )
                for order in evidence:
                    fills[order.trade_id].extend(
                        LiveFillSummary(
                            side="buy" if value.fill.buyer else "sell",
                            price=value.fill.price,
                            quantity=value.fill.quantity,
                            fee=value.fill.fee,
                            fee_asset=value.fill.fee_asset,
                            executed_ms=value.fill.executed_ms,
                        )
                        for value in ExchangeEvidence.model_validate(
                            order.evidence
                        ).fills
                    )
            summaries = []
            for item in selected:
                state = PositionState.model_validate(item.state)
                position = state.position
                protection = state.protection
                if reason == "live_account_stale" and protection == "verified":
                    protection = "last_verified"
                residual_value = None
                if (
                    position
                    and state.status == "residual"
                    and position.mark is not None
                ):
                    with localcontext(RISK_CONTEXT):
                        residual_value = position.quantity * position.mark
                summaries.append(
                    TradeSummary(
                        id=item.id,
                        symbol=item.symbol,
                        status=state.status,
                        protection=protection,
                        alert=state.alert,
                        quantity=position.quantity if position else ZERO,
                        average_entry=position.average_entry if position else None,
                        stop=position.stop if position else None,
                        target=position.target if position else None,
                        residual_value=residual_value,
                        extended=bool(position and position.extended),
                        proceeds=state.proceeds,
                        realized=None if state.fee_pending else state.realized,
                        fills=sorted(fills[item.id], key=lambda fill: fill.executed_ms),
                    )
                )
            return LiveStatus(
                target=target,
                reason="live_manual_required" if paper and not residuals else reason,
                available_usdt=None if paper else snapshot.free_usdt,
                funding_increase_usdt=funding,
                candidates=chosen,
                trades=summaries[: len(history)],
                residuals=summaries[len(history) :],
                next_residual_before=(
                    residuals[-1].id if len(page) > HISTORY_PAGE_SIZE else None
                ),
            )
    except (*STORE_ERRORS, ValueError, ArithmeticError):
        raise HTTPException(503, "Live status is unavailable.") from None


@router.post(
    "/review", dependencies=[Depends(require_browser_origin), Depends(require_owner)]
)
async def review(request: Request) -> Offer:
    action = await read_owner_json(
        request, ReviewRequest, invalid_detail="Invalid Live review request."
    )
    try:
        await mode_service.read()
        async with configured_client() as client:
            return await make_offer(engine, client, bounded_signal(action.signal_id))
    except LiveDenial as error:
        raise HTTPException(409, {"code": str(error)}) from None
    except (*STORE_ERRORS, SpotUnavailable, ValueError, ArithmeticError):
        raise HTTPException(503, "Live review is unavailable.") from None


@router.post("/decision", dependencies=[Depends(require_browser_origin)])
async def decision(
    request: Request, access: Annotated[SessionAccess, Depends(require_owner)]
) -> dict[str, str]:
    action = await read_owner_json(
        request, DecisionRequest, invalid_detail="Invalid Live approval request."
    )
    try:
        await mode_service.read()
        async with configured_client() as client:
            identifier = await decide_offer(
                engine,
                client,
                bounded_signal(action.signal_id),
                action.revision,
                action.approve,
                auth,
                request.cookies.get(COOKIE_NAME),
                access.owner_id,
                request.state.correlation_id,
            )
    except LiveDenial as error:
        if not error.audited:
            await audit_denial(request, access.owner_id, action.signal_id, str(error))
        if str(error) == "live_session_changed":
            raise HTTPException(401, "Sign-in required.") from None
        raise HTTPException(409, {"code": str(error)}) from None
    except HTTPException as error:
        if error.status_code in {400, 409}:
            await audit_denial(
                request,
                access.owner_id,
                action.signal_id,
                "live_connection_unconfigured"
                if error.status_code == 409
                else "live_invalid_signal",
            )
        raise
    except (*STORE_ERRORS, SpotUnavailable, ValueError, ArithmeticError):
        await audit_denial(
            request, access.owner_id, action.signal_id, "live_approval_unavailable"
        )
        raise HTTPException(
            503, "Live approval is unavailable. Check order status."
        ) from None
    return {"trade_id": str(identifier)}


@router.post(
    "/funding", dependencies=[Depends(require_browser_origin)], status_code=204
)
async def funding(
    request: Request, access: Annotated[SessionAccess, Depends(require_owner)]
) -> None:
    action = await read_owner_json(
        request, FundingRequest, invalid_detail="Invalid Live funding confirmation."
    )
    await record_recovery(request, access, action)


@router.post(
    "/recovery", dependencies=[Depends(require_browser_origin)], status_code=204
)
async def recover(
    request: Request, access: Annotated[SessionAccess, Depends(require_owner)]
) -> None:
    action = await read_owner_json(
        request, ExternalCloseRequest, invalid_detail="Invalid Live recovery request."
    )
    await record_recovery(request, access, action)


async def record_recovery(
    request: Request,
    access: SessionAccess,
    action: FundingRequest | ExternalCloseRequest,
) -> None:
    funding_action = isinstance(action, FundingRequest)
    event = "live_owner_funding" if funding_action else "live_owner_close_recovery"
    subject = action.target if funding_action else str(action.trade_id)
    authority = RecoveryAccess(
        target=action.target,
        mode_revision=action.mode_revision,
        auth=auth,
        token=request.cookies.get(COOKIE_NAME),
        owner=access.owner_id,
        correlation=request.state.correlation_id,
    )
    try:
        await mode_service.read()
        async with configured_client() as client:
            if action.target != client.target:
                raise LiveDenial("live_recovery_changed")
            if isinstance(action, FundingRequest):
                if not action.confirmed:
                    raise LiveDenial("live_funding_confirmation_required")
                await confirm_funding(
                    engine, client, authority, Decimal(action.amount_usdt)
                )
            else:
                order_id = int(action.order_id)
                if order_id > 2**63 - 1:
                    raise LiveDenial("live_recovery_order_unverified")
                await recover_close(
                    engine, client, authority, action.trade_id, order_id
                )
    except LiveDenial as error:
        await audit_denial(request, access.owner_id, subject, str(error), event=event)
        if str(error) == "live_session_changed":
            raise HTTPException(401, "Sign-in required.") from None
        raise HTTPException(409, {"code": str(error)}) from None
    except HTTPException:
        await audit_denial(
            request,
            access.owner_id,
            subject,
            "live_connection_unconfigured",
            event=event,
        )
        raise
    except (*STORE_ERRORS, SpotUnavailable, ValueError, ArithmeticError):
        await audit_denial(
            request, access.owner_id, subject, "live_recovery_unavailable", event=event
        )
        raise HTTPException(503, {"code": "live_recovery_unavailable"}) from None


async def audit_denial(
    request: Request,
    actor: int,
    subject: str,
    reason: str,
    *,
    event: str = "live_owner_approval",
) -> None:
    try:
        async with engine.begin() as db:
            await set_trading_environment(db, Environment.LIVE)
            await record_live_event(
                db,
                event,
                "denied",
                subject,
                {"reason": reason},
                actor=actor,
                correlation=request.state.correlation_id,
            )
    except STORE_ERRORS:
        return
