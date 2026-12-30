from typing import Annotated, Literal

import structlog
from app.api.auth import (
    COOKIE_NAME,
    STORE_ERRORS,
    read_owner_json,
    require_browser_origin,
    require_owner,
)
from app.core.config import settings
from app.db.database import engine
from app.services.auth import SessionAccess
from app.services.live_store import mode_evidence
from app.services.passwords import MAX_PASSWORD_LENGTH
from app.services.trading import Environment, OperationMode, TradingSettings
from app.services.trading_modes import (
    Denial,
    ModeDenied,
    TradingModeService,
    TradingModeState,
)
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, SecretStr, StrictBool
from sqlalchemy.ext.asyncio import AsyncConnection

router = APIRouter(prefix="/api/trading-mode")


async def reconcile_mode(db: AsyncConnection, environment: Environment):
    return await mode_evidence(db, settings.binance_spot_target, environment)


mode_service = TradingModeService(
    engine, reconcile=reconcile_mode, require_paper_api_lease=True
)
logger = structlog.get_logger(__name__)
STATE_ERRORS = (*STORE_ERRORS, ValueError)
MODE_ERRORS = {
    Denial.STALE: (
        409,
        "Trading mode changed. Review the current settings and try again.",
    ),
    Denial.INVALID_DESTINATION: (409, "Switch environments in Manual mode."),
    Denial.CONFIRMATION_REQUIRED: (409, "Confirm the requested change to continue."),
    Denial.LIVE_AUTOMATION_LOCKED: (403, "Live Automated is locked until Phase 12."),
    Denial.PASSWORD_REQUIRED: (403, "Re-enter your password to continue."),
    Denial.PASSWORD_INVALID: (403, "Password verification failed."),
    Denial.PASSWORD_THROTTLED: (429, "Try again later."),
    Denial.INVALID_SESSION: (401, "Sign-in required"),
    Denial.PAPER_AUTOMATION_UNAVAILABLE: (
        409,
        "Wait for Paper startup to finish before enabling automation.",
    ),
    Denial.UNRESOLVED: (409, "Order reconciliation could not be completed."),
    Denial.OPEN_POSITIONS: (
        409,
        "Close all open positions before switching environments.",
    ),
    Denial.PENDING_ORDERS: (
        409,
        "Clear all pending orders before switching environments.",
    ),
}


class ModeChangeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    environment: Environment
    operation_mode: OperationMode
    expected_revision: AwareDatetime
    confirmed: StrictBool = False
    final_confirmation: StrictBool = False
    password: (
        Annotated[SecretStr, Field(min_length=1, max_length=MAX_PASSWORD_LENGTH)] | None
    ) = None


class ModeResponse(BaseModel):
    environment: Environment
    operation_mode: OperationMode
    revision: AwareDatetime
    exchange_target: Literal["disabled", "production", "testnet"]

    @classmethod
    def current(cls, state: TradingModeState) -> "ModeResponse":
        return cls(
            environment=state.environment,
            operation_mode=state.operation_mode,
            revision=state.revision,
            exchange_target=settings.binance_spot_target,
        )


def _unavailable(request: Request) -> HTTPException:
    logger.warning(
        "trading_mode_unavailable", correlation_id=str(request.state.correlation_id)
    )
    return HTTPException(503, "Trading mode unavailable.")


async def initialize_trading_mode() -> None:
    try:
        await mode_service.reset_on_startup()
    except STATE_ERRORS:
        logger.warning("trading_mode_startup_pending")


@router.get("", dependencies=[Depends(require_owner)])
async def get_mode(request: Request) -> ModeResponse:
    try:
        return ModeResponse.current(await mode_service.read())
    except STATE_ERRORS:
        raise _unavailable(request) from None


@router.post("", dependencies=[Depends(require_browser_origin)])
async def change_mode(
    request: Request, access: Annotated[SessionAccess, Depends(require_owner)]
) -> ModeResponse:
    change = await read_owner_json(
        request, ModeChangeRequest, invalid_detail="Invalid trading mode request."
    )
    try:
        state = await mode_service.change(
            TradingSettings(change.environment, change.operation_mode),
            change.expected_revision,
            confirmed=change.confirmed,
            final_confirmation=change.final_confirmation,
            password=change.password.get_secret_value() if change.password else None,
            token=request.cookies.get(COOKIE_NAME),
            actor_id=access.owner_id,
            correlation_id=request.state.correlation_id,
        )
        return ModeResponse.current(state)
    except ModeDenied as denied:
        code, detail = MODE_ERRORS[denied.reason]
        headers = (
            {"Retry-After": str(denied.retry_after)} if denied.retry_after else None
        )
        raise HTTPException(code, detail, headers=headers) from None
    except STATE_ERRORS:
        raise _unavailable(request) from None
