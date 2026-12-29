from datetime import UTC, datetime
from typing import Annotated

from app.api.auth import STORE_ERRORS, require_owner
from app.db.database import engine
from app.services.opportunity_store import (
    OpportunityDetail,
    OpportunitySnapshot,
    read_opportunities,
)
from fastapi import APIRouter, Depends, HTTPException, Path

router = APIRouter(
    prefix="/api/market-data/opportunities", dependencies=[Depends(require_owner)]
)


def utc_now() -> datetime:
    return datetime.now(UTC)


@router.get("")
async def list_opportunities() -> OpportunitySnapshot:
    try:
        result = await read_opportunities(engine, utc_now)
    except (*STORE_ERRORS, ValueError):
        raise HTTPException(503, "Opportunity analysis is unavailable") from None
    assert isinstance(result, OpportunitySnapshot)
    return result


@router.get(
    "/{opportunity_id}", responses={404: {"description": "Opportunity unavailable"}}
)
async def get_opportunity(
    opportunity_id: Annotated[str, Path(pattern=r"^[1-9][0-9]{0,18}$")],
) -> OpportunityDetail:
    identifier = int(opportunity_id)
    if identifier > 2**63 - 1:
        raise HTTPException(404, "Opportunity unavailable")
    try:
        result = await read_opportunities(engine, utc_now, identifier)
    except (*STORE_ERRORS, ValueError):
        raise HTTPException(503, "Opportunity analysis is unavailable") from None
    if not isinstance(result, OpportunityDetail):
        raise HTTPException(404, "Opportunity unavailable")
    return result
