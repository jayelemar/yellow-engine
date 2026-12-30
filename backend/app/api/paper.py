"""Owner access to simulated Paper approvals and account activity."""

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
from app.services.paper_store import PaperStatus, decide_approval, read_paper_status
from app.services.risk_engine import RiskModel
from app.services.trading_modes import read_mode_state
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import AwareDatetime, Field, StrictBool

router = APIRouter(prefix="/api/paper")


class ApprovalAction(RiskModel):
    signal_id: Annotated[str, Field(pattern=r"^[1-9][0-9]{0,18}$")]
    expected_revision: Annotated[int, Field(ge=1, strict=True)]
    expected_mode_revision: AwareDatetime
    approve: StrictBool


def utc_now() -> datetime:
    return datetime.now(UTC)


@router.get("", dependencies=[Depends(require_owner)])
async def paper_status(request: Request) -> PaperStatus:
    if request.query_params:
        raise HTTPException(400, "Paper uses the current trading environment.")
    try:
        async with engine.connect() as connection:
            db = await connection.execution_options(isolation_level="REPEATABLE READ")
            async with db.begin():
                mode = await read_mode_state(db)
                return await read_paper_status(db, mode, utc_now())
    except (*STORE_ERRORS, ValueError):
        raise HTTPException(503, "Paper status is unavailable.") from None


@router.post("/approval", dependencies=[Depends(require_browser_origin)])
async def paper_approval(
    request: Request, access: Annotated[SessionAccess, Depends(require_owner)]
) -> dict[str, str]:
    if request.query_params:
        raise HTTPException(400, "Paper uses the current trading environment.")
    action = await read_owner_json(
        request, ApprovalAction, invalid_detail="Invalid Paper approval."
    )
    signal_id = int(action.signal_id)
    if signal_id > 2**63 - 1:
        raise HTTPException(400, "Invalid Paper approval.")
    token = request.cookies.get(COOKIE_NAME)
    try:
        async with engine.begin() as db:
            mode = await read_mode_state(db, for_write=True)
            active = await auth.lock_active_session(db, token)
            if active is None or active.owner_id != access.owner_id:
                raise HTTPException(401, "Sign-in required.")
            error = await decide_approval(
                db,
                mode,
                utc_now,
                signal_id,
                action.expected_revision,
                action.expected_mode_revision,
                action.approve,
                access.owner_id,
                request.state.correlation_id,
            )
            if error is None and not await auth.record_session_activity(
                db, token, access.owner_id
            ):
                raise HTTPException(401, "Sign-in required.")
    except (*STORE_ERRORS, ValueError):
        raise HTTPException(503, "Paper approval is unavailable.") from None
    if error:
        raise HTTPException(
            409, {"code": error, "message": "Review the current Paper approval."}
        )
    return {"status": "processed"}
