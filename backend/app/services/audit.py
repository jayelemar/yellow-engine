from enum import StrEnum
from uuid import UUID, uuid4

from app.models.schema import audit_events
from sqlalchemy.ext.asyncio import AsyncConnection


class SecurityAction(StrEnum):
    SEED = "owner_seed"
    LOGIN = "login"
    REAUTHENTICATION = "reauthentication"
    LOGOUT = "logout"
    AUTHORIZE = "authorize"


class SecurityOutcome(StrEnum):
    SUCCESS = "success"
    ALREADY_EXISTS = "already_exists"
    DENIED = "denied"
    THROTTLED = "throttled"


class SecurityReason(StrEnum):
    INVALID_CREDENTIALS = "invalid_credentials"
    CREDENTIALS_DIFFER = "credentials_differ"
    ATTEMPT_LIMIT = "attempt_limit"
    INVALID_SESSION = "invalid_session"
    UNTRUSTED_HOST = "untrusted_host"
    UNTRUSTED_ORIGIN = "untrusted_origin"
    INVALID_REQUEST = "invalid_request"


async def audit_security(
    connection: AsyncConnection,
    action: SecurityAction,
    outcome: SecurityOutcome,
    correlation_id: UUID,
    *,
    actor_id: int | None = None,
    reason: SecurityReason | None = None,
) -> None:
    await connection.execute(
        audit_events.insert()
        .inline()
        .values(
            id=uuid4(),
            actor_id=actor_id,
            category="security",
            action=action.value,
            target="owner_account"
            if action == SecurityAction.SEED
            else "owner_session",
            outcome=outcome.value,
            correlation_id=correlation_id,
            details={"reason": reason.value} if reason else {},
        )
    )
