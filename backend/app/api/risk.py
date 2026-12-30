from datetime import UTC, datetime
from typing import Annotated

from app.api.auth import (
    COOKIE_NAME,
    STORE_ERRORS,
    auth,
    read_owner_json,
    require_browser_origin,
    require_owner,
)
from app.db.database import engine
from app.services.auth import SessionAccess
from app.services.paper_account import fund_wallet, load_wallet
from app.services.risk_engine import Policy, PositiveAmount, RiskModel
from app.services.risk_store import (
    RiskRejected,
    RiskStatus,
    acknowledge_protection,
    change_policy,
    publish_risk_transitions,
    record_risk_event,
    risk_status,
)
from app.services.trading import Environment
from app.services.trading_modes import read_mode_state
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import AwareDatetime, Field


async def reject_query(request: Request) -> None:
    if request.query_params:
        raise HTTPException(400, "Risk endpoints use the current trading environment.")


router = APIRouter(prefix="/api/risk", dependencies=[Depends(reject_query)])


class Revision(RiskModel):
    expected_mode_revision: AwareDatetime
    expected_policy_revision: Annotated[int, Field(ge=0, strict=True)]


class SettingsChange(Revision):
    policy: Policy


class ConfirmBudget(Revision):
    confirmed_usdt: PositiveAmount


class ConfirmPaperFunding(ConfirmBudget):
    pass


ERRORS = {
    "risk_state_changed": (
        409,
        "Risk settings changed. Refresh and review the current values.",
    ),
    "risk_fx_future": (400, "The FX observation time must be in the past or present."),
    "risk_fx_not_confirmed": (409, "Review and confirm the current PHP conversion."),
    "risk_protection_active": (
        409,
        "Fresh evidence must show drawdown below the limit.",
    ),
    "paper_funding_confirmation_required": (
        409,
        "Confirm the Paper funding adjustment separately.",
    ),
    "paper_funding_exceeds_free_cash": (
        409,
        "The Paper adjustment exceeds unreserved USDT.",
    ),
    "paper_account_unreconciled": (
        409,
        "The Paper account needs reconciliation before funding.",
    ),
    "paper_environment_required": (
        409,
        "Select the Paper environment to adjust simulated funding.",
    ),
}


def utc_now() -> datetime:
    return datetime.now(UTC)


@router.get("", dependencies=[Depends(require_owner)])
async def get_risk() -> RiskStatus:
    try:
        async with engine.connect() as connection:
            db = await connection.execution_options(isolation_level="REPEATABLE READ")
            async with db.begin():
                mode = await read_mode_state(db)
                return await risk_status(db, mode, utc_now())
    except (*STORE_ERRORS, ValueError):
        raise HTTPException(503, "Risk status is unavailable.") from None


async def mutate(
    request: Request,
    access: SessionAccess,
    change: Revision,
) -> RiskStatus:
    token = request.cookies.get(COOKIE_NAME)
    actor = access.owner_id
    correlation = request.state.correlation_id
    try:
        async with engine.begin() as db:
            mode = await read_mode_state(db, for_write=True)
            active = await auth.lock_active_session(db, token)
            if active is None or active.owner_id != actor:
                raise HTTPException(401, "Sign-in required")
            now = utc_now()
            current = await risk_status(db, mode, now, for_write=True)
            try:
                if (change.expected_mode_revision, change.expected_policy_revision) != (
                    mode.revision,
                    current.policy_revision,
                ):
                    raise RiskRejected("risk_state_changed")
                if isinstance(change, SettingsChange):
                    if (
                        change.policy.fx is not None
                        and change.policy.fx.observed_at > now
                    ):
                        raise RiskRejected("risk_fx_future")
                    if (
                        mode.environment == Environment.PAPER
                        and change.policy.opening_usdt != current.policy.opening_usdt
                        and await load_wallet(db) is not None
                    ):
                        raise RiskRejected("paper_funding_confirmation_required")
                    funding_fx = (
                        current.funding_fx
                        if change.policy.opening_usdt == current.policy.opening_usdt
                        else None
                    )
                    await change_policy(
                        db, mode, current, change.policy, funding_fx, actor, correlation
                    )
                elif isinstance(change, ConfirmBudget):
                    direct = isinstance(change, ConfirmPaperFunding)
                    funding_fx = None if direct else current.policy.fx
                    if direct:
                        if mode.environment != Environment.PAPER:
                            raise RiskRejected("paper_environment_required")
                    elif (
                        funding_fx is None
                        or current.conversion_preview != change.confirmed_usdt
                    ):
                        raise RiskRejected("risk_fx_not_confirmed")
                    policy = current.policy.model_copy(
                        update={"opening_usdt": change.confirmed_usdt}
                    )
                    if (
                        mode.environment == Environment.PAPER
                        and await load_wallet(db) is not None
                    ):
                        try:
                            await fund_wallet(
                                db,
                                mode,
                                now,
                                change.confirmed_usdt,
                                funding_fx,
                                f"funding:{current.policy_revision + 1}",
                                actor,
                                correlation,
                            )
                        except ValueError as error:
                            if str(error) not in ERRORS:
                                raise
                            raise RiskRejected(str(error)) from None
                    await change_policy(
                        db, mode, current, policy, funding_fx, actor, correlation
                    )
                else:
                    await acknowledge_protection(db, mode, current, actor, correlation)
                if not await auth.record_session_activity(db, token, actor):
                    raise HTTPException(401, "Sign-in required")
            except RiskRejected as denied:
                await record_risk_event(
                    db,
                    mode,
                    "risk_mutation_denied",
                    {"reason": denied.reason},
                    actor_id=actor,
                    correlation_id=correlation,
                    outcome="denied",
                )
                error = denied
            else:
                updated = await risk_status(db, mode, utc_now())
                await publish_risk_transitions(db, mode, updated)
                return await risk_status(db, mode, utc_now())
    except (*STORE_ERRORS, ValueError):
        raise HTTPException(503, "Risk settings are unavailable.") from None
    code, detail = ERRORS[error.reason]
    raise HTTPException(code, {"code": error.reason, "message": detail})


@router.put("/settings", dependencies=[Depends(require_browser_origin)])
async def update_settings(
    request: Request,
    access: Annotated[SessionAccess, Depends(require_owner)],
) -> RiskStatus:
    change = await read_owner_json(
        request, SettingsChange, invalid_detail="Invalid risk settings."
    )
    return await mutate(request, access, change)


@router.post("/confirm-budget", dependencies=[Depends(require_browser_origin)])
async def confirm_budget(
    request: Request,
    access: Annotated[SessionAccess, Depends(require_owner)],
) -> RiskStatus:
    change = await read_owner_json(
        request, ConfirmBudget, invalid_detail="Invalid budget confirmation."
    )
    return await mutate(request, access, change)


@router.post("/acknowledge-protection", dependencies=[Depends(require_browser_origin)])
async def acknowledge_protection_route(
    request: Request,
    access: Annotated[SessionAccess, Depends(require_owner)],
) -> RiskStatus:
    change = await read_owner_json(
        request, Revision, invalid_detail="Invalid protection acknowledgment."
    )
    return await mutate(request, access, change)


@router.post("/confirm-paper-funding", dependencies=[Depends(require_browser_origin)])
async def confirm_paper_funding(
    request: Request,
    access: Annotated[SessionAccess, Depends(require_owner)],
) -> RiskStatus:
    change = await read_owner_json(
        request,
        ConfirmPaperFunding,
        invalid_detail="Invalid Paper funding confirmation.",
    )
    return await mutate(request, access, change)
