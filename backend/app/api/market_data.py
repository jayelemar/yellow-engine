from datetime import UTC, datetime

from app.api.auth import require_owner
from app.core.market_constants import MARKET_SETTINGS
from app.db.database import engine
from app.services.market_store import ScannerStatus, scanner_status
from asyncpg import PostgresError
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.exc import SQLAlchemyError

router = APIRouter(prefix="/api/market-data")


@router.get("", dependencies=[Depends(require_owner)])
async def read_market_data() -> ScannerStatus:
    try:
        return await scanner_status(
            engine, datetime.now(UTC), MARKET_SETTINGS.favorites
        )
    except (SQLAlchemyError, PostgresError, OSError):
        raise HTTPException(503, "Market data status is unavailable") from None
