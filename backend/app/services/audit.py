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


async def append_audit(
    connection: AsyncConnection,
    action: str,
    outcome: str,
    correlation_id: UUID,
    *,
    category: str,
    target: str,
    actor_id: int | None,
    details: dict[str, str],
    environment: str | None = None,
) -> None:
    await connection.execute(
        audit_events.insert()
        .inline()
        .values(
            id=uuid4(),
            actor_id=actor_id,
            environment=environment,
            category=category,
            action=action,
            target=target,
            outcome=outcome,
            correlation_id=correlation_id,
            details=details,
        )
    )


async def audit_security(
    connection: AsyncConnection,
    action: SecurityAction,
    outcome: SecurityOutcome,
    correlation_id: UUID,
    *,
    actor_id: int | None = None,
    reason: SecurityReason | None = None,
) -> None:
    await append_audit(
        connection,
        action.value,
        outcome.value,
        correlation_id,
        category="security",
        target="owner_account" if action == SecurityAction.SEED else "owner_session",
        actor_id=actor_id,
        details={"reason": reason.value} if reason else {},
    )
