from asyncio import Lock, sleep, timeout
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from uuid import UUID, uuid4

import structlog
from app.models.schema import app_settings, orders, positions
from app.services.audit import append_audit
from app.services.auth import AuthResult, AuthService
from app.services.market_store import lease_tenure
from app.services.trading import (
    Environment,
    OperationMode,
    TradingSettings,
    set_trading_environment,
)
from sqlalchemy import exists, func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

TERMINAL_ORDERS = ("filled", "canceled", "cancelled", "rejected", "expired")
KNOWN_ACTIVE_ORDERS = ("new", "open", "partially_filled")
STARTUP_RESET_TIMEOUT_SECONDS = 2
PAPER_API_LEASE = 51731905


@dataclass(frozen=True)
class TradingModeState(TradingSettings):
    revision: datetime


@dataclass(frozen=True)
class Reconciliation:
    open_positions: bool = False
    pending_orders: bool = False
    resolved: bool = True


class Denial(StrEnum):
    STALE = "stale_state"
    INVALID_DESTINATION = "invalid_destination"
    CONFIRMATION_REQUIRED = "confirmation_required"
    LIVE_AUTOMATION_LOCKED = "live_automation_locked"
    PASSWORD_REQUIRED = "password_required"
    PASSWORD_INVALID = "password_invalid"
    PASSWORD_THROTTLED = "password_throttled"
    INVALID_SESSION = "invalid_session"
    PAPER_AUTOMATION_UNAVAILABLE = "paper_automation_unavailable"
    UNRESOLVED = "reconciliation_unresolved"
    OPEN_POSITIONS = "open_positions"
    PENDING_ORDERS = "pending_orders"


class ModeDenied(Exception):
    def __init__(self, reason: Denial, *, retry_after: int | None = None) -> None:
        super().__init__(reason.value)
        self.reason = reason
        self.retry_after = retry_after


async def reconcile_local(
    connection: AsyncConnection, environment: Environment
) -> Reconciliation:
    """Phase 3 reconciliation uses local status only, with no exchange access."""
    await set_trading_environment(connection, environment)
    result = await connection.execute(
        select(
            exists().where(positions.c.closed_at.is_(None)),
            exists().where(orders.c.state.not_in(TERMINAL_ORDERS)),
            exists().where(
                orders.c.state.not_in(TERMINAL_ORDERS + KNOWN_ACTIVE_ORDERS)
            ),
        )
    )
    open_positions, pending_orders, unresolved = result.one()
    return Reconciliation(open_positions, pending_orders, not unresolved)


async def audit_mode(
    connection: AsyncConnection,
    previous: TradingSettings,
    target: TradingSettings,
    correlation_id: UUID,
    *,
    actor_id: int | None = None,
    denial: Denial | None = None,
) -> None:
    environment = previous.environment if denial else target.environment
    await set_trading_environment(connection, environment)
    details = {
        "from": f"{previous.environment} {previous.operation_mode}",
        "to": f"{target.environment} {target.operation_mode}",
    }
    if denial:
        details["reason"] = denial.value
    await append_audit(
        connection,
        "reset_trading_mode" if actor_id is None else "change_trading_mode",
        "denied" if denial else "success",
        correlation_id,
        category="mode",
        target="trading_settings",
        actor_id=actor_id,
        environment=environment.value,
        details=details,
    )


async def read_mode_state(
    connection: AsyncConnection, *, for_write: bool = False, lock: bool = True
) -> TradingModeState:
    query = select(
        app_settings.c.environment,
        app_settings.c.operation_mode,
        app_settings.c.updated_at,
    ).where(app_settings.c.id == 1)
    # A status read can follow a timed-out write that is still committing.
    if lock:
        query = query.with_for_update(read=not for_write)
    environment, mode, revision = (await connection.execute(query)).one()
    return TradingModeState(Environment(environment), OperationMode(mode), revision)


async def _write_state(
    connection: AsyncConnection, target: TradingSettings
) -> TradingModeState:
    revision = await connection.scalar(
        app_settings.update()
        .where(app_settings.c.id == 1)
        .values(
            environment=target.environment.value,
            operation_mode=target.operation_mode.value,
            updated_at=func.greatest(
                func.clock_timestamp(),
                app_settings.c.updated_at + timedelta(microseconds=1),
            ),
        )
        .returning(app_settings.c.updated_at)
    )
    if revision is None:
        raise ValueError("Trading settings are missing")
    return TradingModeState(target.environment, target.operation_mode, revision)


async def reset_operation_mode(connection: AsyncConnection) -> None:
    previous = await read_mode_state(connection, for_write=True)
    if previous.operation_mode == OperationMode.AUTOMATED:
        target = TradingSettings(previous.environment, OperationMode.MANUAL)
        await _write_state(connection, target)
        await audit_mode(connection, previous, target, uuid4())


async def paper_api_ready(db: AsyncConnection) -> bool:
    # Call with the mode row locked to observe readiness after the reset commits.
    return await lease_tenure(db, PAPER_API_LEASE) is not None


async def maintain_paper_api_lease(database: AsyncEngine) -> None:
    while True:
        try:
            async with database.connect() as db:
                acquired = False
                try:
                    async with db.begin():
                        await db.execute(text("SET LOCAL lock_timeout = '1s'"))
                        mode = await read_mode_state(db, lock=False)
                        if (
                            mode.environment == Environment.PAPER
                            and (await read_mode_state(db, for_write=True)).environment
                            == Environment.PAPER
                            and not await paper_api_ready(db)
                        ):
                            # Entry and mode changes also hold the settings row.
                            await reset_operation_mode(db)
                            acquired = bool(
                                await db.scalar(
                                    text("SELECT pg_try_advisory_lock(:key)"),
                                    {"key": PAPER_API_LEASE},
                                )
                            )
                    while acquired:
                        await sleep(2)
                        async with db.begin():
                            await db.execute(text("SELECT 1"))
                finally:
                    if acquired and not db.invalidated:
                        # A pooled session must never carry startup authorization.
                        await db.invalidate()
        except (OSError, SQLAlchemyError):
            structlog.get_logger(__name__).warning("paper_api_lease_retry")
        await sleep(1)


class TradingModeService:
    def __init__(
        self,
        database: AsyncEngine,
        *,
        reconcile: Callable[
            [AsyncConnection, Environment], Awaitable[Reconciliation]
        ] = (reconcile_local),
        allow_live_automated: bool = False,
        require_paper_api_lease: bool = False,
    ) -> None:
        self.database = database
        self.auth = AuthService(database)
        self.reconcile = reconcile
        self.allow_live_automated = allow_live_automated
        self.require_paper_api_lease = require_paper_api_lease
        self._startup_lock = Lock()
        self._startup_pending = True

    async def reset_on_startup(self) -> None:
        async with timeout(STARTUP_RESET_TIMEOUT_SECONDS), self._startup_lock:
            self._startup_pending = True
            await self._reset()

    async def _ensure_started(self) -> None:
        if self._startup_pending:
            async with timeout(STARTUP_RESET_TIMEOUT_SECONDS), self._startup_lock:
                if self._startup_pending:
                    await self._reset()

    async def _reset(self) -> None:
        async with self.database.begin() as connection:
            await connection.execute(text("SET LOCAL lock_timeout = '1s'"))
            await reset_operation_mode(connection)
        self._startup_pending = False

    async def read(self) -> TradingModeState:
        await self._ensure_started()
        async with self.database.connect() as connection:
            return await read_mode_state(connection)

    async def change(
        self,
        target: TradingSettings,
        expected_revision: datetime,
        *,
        confirmed: bool,
        final_confirmation: bool,
        password: str | None,
        token: str | None,
        actor_id: int,
        correlation_id: UUID,
    ) -> TradingModeState:
        await self._ensure_started()
        async with self.database.begin() as connection:
            previous = await read_mode_state(connection, for_write=True)
            try:
                changed = await self._check_transition(
                    connection, previous, target, expected_revision, confirmed=confirmed
                )
                if changed and self._activates_live(target):
                    await self._verify_live_activation(
                        token, password, final_confirmation, correlation_id
                    )
                access = await self.auth.lock_active_session(connection, token)
                if access is None or access.owner_id != actor_id:
                    raise ModeDenied(Denial.INVALID_SESSION)
                if changed and not await self.auth.record_session_activity(
                    connection, token, actor_id
                ):
                    raise ModeDenied(Denial.INVALID_SESSION)
            except ModeDenied as denied:
                # Let the settings lock go before recording a rejected transition.
                rejection = denied
            else:
                if not changed:
                    return previous
                state = await _write_state(connection, target)
                await audit_mode(
                    connection, previous, target, correlation_id, actor_id=actor_id
                )
                return state

        async with self.database.begin() as connection:
            await audit_mode(
                connection,
                previous,
                target,
                correlation_id,
                actor_id=actor_id,
                denial=rejection.reason,
            )
        raise rejection

    async def _check_transition(
        self,
        connection: AsyncConnection,
        previous: TradingModeState,
        target: TradingSettings,
        expected_revision: datetime,
        *,
        confirmed: bool,
    ) -> bool:
        if self._activates_live(target) and not self.allow_live_automated:
            raise ModeDenied(Denial.LIVE_AUTOMATION_LOCKED)
        if previous.revision != expected_revision:
            raise ModeDenied(Denial.STALE)
        switching_environment = target.environment != previous.environment
        switching_mode = target.operation_mode != previous.operation_mode
        if not (switching_environment or switching_mode):
            return False
        if switching_environment and target.operation_mode != OperationMode.MANUAL:
            raise ModeDenied(Denial.INVALID_DESTINATION)
        if (
            switching_environment or target.operation_mode == OperationMode.AUTOMATED
        ) and not confirmed:
            raise ModeDenied(Denial.CONFIRMATION_REQUIRED)
        if (
            self.require_paper_api_lease
            and target.environment == Environment.PAPER
            and target.operation_mode == OperationMode.AUTOMATED
            and not await paper_api_ready(connection)
        ):
            raise ModeDenied(Denial.PAPER_AUTOMATION_UNAVAILABLE)

        await self._check_reconciliation(
            connection, previous.environment, switching_environment
        )
        if switching_environment:
            await self._check_reconciliation(
                connection, target.environment, switching_environment
            )
        return True

    async def _check_reconciliation(
        self,
        connection: AsyncConnection,
        environment: Environment,
        switching_environment: bool,
    ) -> None:
        result = await self.reconcile(connection, environment)
        if not result.resolved:
            raise ModeDenied(Denial.UNRESOLVED)
        if switching_environment:
            if result.open_positions:
                raise ModeDenied(Denial.OPEN_POSITIONS)
            if result.pending_orders:
                raise ModeDenied(Denial.PENDING_ORDERS)

    @staticmethod
    def _activates_live(target: TradingSettings) -> bool:
        return (
            target.environment == Environment.LIVE
            and target.operation_mode == OperationMode.AUTOMATED
        )

    async def _verify_live_activation(
        self,
        token: str | None,
        password: str | None,
        confirmed: bool,
        correlation_id: UUID,
    ) -> None:
        if not confirmed:
            raise ModeDenied(Denial.CONFIRMATION_REQUIRED)
        if password is None:
            raise ModeDenied(Denial.PASSWORD_REQUIRED)
        attempt = await self.auth.reauthenticate(token, password, correlation_id)
        if attempt.result == AuthResult.THROTTLED:
            raise ModeDenied(Denial.PASSWORD_THROTTLED, retry_after=attempt.retry_after)
        if attempt.result == AuthResult.INVALID_SESSION:
            raise ModeDenied(Denial.INVALID_SESSION)
        if attempt.result != AuthResult.SUCCESS:
            raise ModeDenied(Denial.PASSWORD_INVALID)
