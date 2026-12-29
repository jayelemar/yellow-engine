import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from hashlib import sha256
from math import ceil
from secrets import token_urlsafe
from uuid import UUID

from app.models.schema import auth_throttles, owners, sessions
from app.services.audit import (
    SecurityAction,
    SecurityOutcome,
    SecurityReason,
    audit_security,
)
from app.services.passwords import normalize_email, verify_password
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

IDLE_LIMIT = timedelta(minutes=30)
ABSOLUTE_LIMIT = timedelta(hours=12)
ATTEMPT_WINDOW = timedelta(minutes=15)
LOCK_DURATION = timedelta(minutes=15)
MAX_FAILURES = 5
_TOKEN_FORMAT = re.compile(r"[A-Za-z0-9_-]{43}")


class AuthResult(StrEnum):
    SUCCESS = "success"
    INVALID_CREDENTIALS = "invalid_credentials"
    INVALID_SESSION = "invalid_session"
    THROTTLED = "throttled"


@dataclass(frozen=True)
class Attempt:
    result: AuthResult
    retry_after: int | None = None


@dataclass(frozen=True)
class SessionAccess:
    owner_id: int
    expires_in_ms: int


def _verifier(token: str | None) -> bytes | None:
    if token and _TOKEN_FORMAT.fullmatch(token):
        return sha256(token.encode("ascii")).digest()
    return None


def _active_session(verifier: bytes):
    return (
        (sessions.c.verifier == verifier)
        & sessions.c.revoked_at.is_(None)
        & (sessions.c.created_at > func.clock_timestamp() - ABSOLUTE_LIMIT)
        & (sessions.c.last_activity_at > func.clock_timestamp() - IDLE_LIMIT)
    )


async def _get_session(
    connection: AsyncConnection, token: str | None, *, lock: bool = False
) -> SessionAccess | None:
    verifier = _verifier(token)
    if verifier is None:
        return None
    statement = select(
        sessions.c.owner_id,
        sessions.c.created_at,
        sessions.c.last_activity_at,
    ).where(_active_session(verifier))
    if lock:
        statement = statement.with_for_update()
    row = (await connection.execute(statement)).one_or_none()
    if row is None:
        return None
    now = await _database_time(connection)
    deadline = min(row.created_at + ABSOLUTE_LIMIT, row.last_activity_at + IDLE_LIMIT)
    if now >= deadline:
        return None
    return SessionAccess(row.owner_id, ceil((deadline - now).total_seconds() * 1000))


async def _database_time(connection: AsyncConnection) -> datetime:
    return (await connection.execute(select(func.clock_timestamp()))).scalar_one()


async def _verify_attempt(
    connection: AsyncConnection,
    action: SecurityAction,
    correlation_id: UUID,
    password: str,
    encoded: str | None,
    actor_id: int | None,
) -> Attempt:
    row_filter = auth_throttles.c.purpose == action.value
    throttle = (
        await connection.execute(
            select(auth_throttles).where(row_filter).with_for_update()
        )
    ).one()
    now = await _database_time(connection)

    if throttle.locked_until is not None and now < throttle.locked_until:
        await audit_security(
            connection,
            action,
            SecurityOutcome.THROTTLED,
            correlation_id,
            actor_id=actor_id,
            reason=SecurityReason.ATTEMPT_LIMIT,
        )
        return Attempt(
            AuthResult.THROTTLED, ceil((throttle.locked_until - now).total_seconds())
        )

    if await verify_password(encoded, password):
        await connection.execute(
            auth_throttles.update()
            .where(row_filter)
            .values(failures=[], locked_until=None)
        )
        return Attempt(AuthResult.SUCCESS)

    now = await _database_time(connection)
    failures = [
        failure for failure in throttle.failures if failure > now - ATTEMPT_WINDOW
    ]
    failures.append(now)
    locked = len(failures) >= MAX_FAILURES
    await connection.execute(
        auth_throttles.update()
        .where(row_filter)
        .values(
            failures=failures,
            locked_until=now + LOCK_DURATION if locked else None,
        )
    )
    await audit_security(
        connection,
        action,
        SecurityOutcome.DENIED,
        correlation_id,
        actor_id=actor_id,
        reason=SecurityReason.INVALID_CREDENTIALS,
    )
    if locked:
        await audit_security(
            connection,
            action,
            SecurityOutcome.THROTTLED,
            correlation_id,
            actor_id=actor_id,
            reason=SecurityReason.ATTEMPT_LIMIT,
        )
        return Attempt(AuthResult.THROTTLED, ceil(LOCK_DURATION.total_seconds()))
    return Attempt(AuthResult.INVALID_CREDENTIALS)


class AuthService:
    def __init__(self, database: AsyncEngine) -> None:
        self.database = database

    @staticmethod
    async def lock_active_session(
        connection: AsyncConnection, token: str | None
    ) -> SessionAccess | None:
        return await _get_session(connection, token, lock=True)

    @staticmethod
    async def record_session_activity(
        connection: AsyncConnection, token: str | None, owner_id: int
    ) -> bool:
        verifier = _verifier(token)
        if verifier is None:
            return False
        touched_owner = await connection.scalar(
            sessions.update()
            .where(_active_session(verifier), sessions.c.owner_id == owner_id)
            .values(last_activity_at=func.clock_timestamp())
            .returning(sessions.c.owner_id)
        )
        return touched_owner is not None

    async def login(
        self, email: str, password: str, prior_token: str | None, correlation_id: UUID
    ) -> tuple[Attempt, str | None]:
        normalized = normalize_email(email)
        async with self.database.begin() as connection:
            owner = (
                await connection.execute(
                    select(owners.c.id, owners.c.password_hash).where(
                        owners.c.id == 1, owners.c.email == normalized
                    )
                )
            ).one_or_none()
            attempt = await _verify_attempt(
                connection,
                SecurityAction.LOGIN,
                correlation_id,
                password,
                owner.password_hash if owner else None,
                owner.id if owner else None,
            )
            if attempt.result != AuthResult.SUCCESS or owner is None:
                return attempt, None

            prior = _verifier(prior_token)
            if prior is not None:
                await connection.execute(
                    sessions.update()
                    .where(
                        sessions.c.verifier == prior, sessions.c.revoked_at.is_(None)
                    )
                    .values(revoked_at=func.clock_timestamp())
                )
            token = token_urlsafe(32)
            now = await _database_time(connection)
            await connection.execute(
                sessions.insert().values(
                    verifier=_verifier(token),
                    owner_id=owner.id,
                    created_at=now,
                    last_activity_at=now,
                )
            )
            await audit_security(
                connection,
                SecurityAction.LOGIN,
                SecurityOutcome.SUCCESS,
                correlation_id,
                actor_id=owner.id,
            )
            return attempt, token

    async def session(
        self, token: str | None, correlation_id: UUID, *, touch: bool = False
    ) -> SessionAccess | None:
        async with self.database.begin() as connection:
            access = await _get_session(connection, token, lock=touch)
            if access is None:
                await audit_security(
                    connection,
                    SecurityAction.AUTHORIZE,
                    SecurityOutcome.DENIED,
                    correlation_id,
                    reason=SecurityReason.INVALID_SESSION,
                )
            elif touch:
                await self.record_session_activity(connection, token, access.owner_id)
                access = await _get_session(connection, token)
            return access

    async def logout(self, token: str | None, correlation_id: UUID) -> bool:
        async with self.database.begin() as connection:
            access = await _get_session(connection, token, lock=True)
            if access is None:
                await audit_security(
                    connection,
                    SecurityAction.AUTHORIZE,
                    SecurityOutcome.DENIED,
                    correlation_id,
                    reason=SecurityReason.INVALID_SESSION,
                )
                await audit_security(
                    connection,
                    SecurityAction.LOGOUT,
                    SecurityOutcome.DENIED,
                    correlation_id,
                    reason=SecurityReason.INVALID_SESSION,
                )
                return False
            await connection.execute(
                sessions.update()
                .where(sessions.c.verifier == _verifier(token))
                .values(revoked_at=func.clock_timestamp())
            )
            await audit_security(
                connection,
                SecurityAction.LOGOUT,
                SecurityOutcome.SUCCESS,
                correlation_id,
                actor_id=access.owner_id,
            )
            return True

    async def reauthenticate(
        self, token: str | None, password: str, correlation_id: UUID
    ) -> Attempt:
        """Verify password re-entry for this request, with no reusable proof."""
        async with self.database.begin() as connection:
            access = await _get_session(connection, token, lock=True)
            if access is None:
                await audit_security(
                    connection,
                    SecurityAction.REAUTHENTICATION,
                    SecurityOutcome.DENIED,
                    correlation_id,
                    reason=SecurityReason.INVALID_SESSION,
                )
                return Attempt(AuthResult.INVALID_SESSION)
            encoded = await connection.scalar(
                select(owners.c.password_hash).where(owners.c.id == access.owner_id)
            )
            attempt = await _verify_attempt(
                connection,
                SecurityAction.REAUTHENTICATION,
                correlation_id,
                password,
                encoded,
                access.owner_id,
            )
            if attempt.result == AuthResult.SUCCESS:
                if await _get_session(connection, token) is None:
                    await audit_security(
                        connection,
                        SecurityAction.REAUTHENTICATION,
                        SecurityOutcome.DENIED,
                        correlation_id,
                        actor_id=access.owner_id,
                        reason=SecurityReason.INVALID_SESSION,
                    )
                    return Attempt(AuthResult.INVALID_SESSION)
                await audit_security(
                    connection,
                    SecurityAction.REAUTHENTICATION,
                    SecurityOutcome.SUCCESS,
                    correlation_id,
                    actor_id=access.owner_id,
                )
            return attempt

    async def deny(self, correlation_id: UUID, reason: SecurityReason) -> None:
        async with self.database.begin() as connection:
            await audit_security(
                connection,
                SecurityAction.AUTHORIZE,
                SecurityOutcome.DENIED,
                correlation_id,
                reason=reason,
            )
