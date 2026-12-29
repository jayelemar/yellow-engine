from typing import Annotated
from uuid import uuid4

import structlog
from app.db.database import engine
from app.services.audit import SecurityReason
from app.services.auth import ABSOLUTE_LIMIT, AuthResult, AuthService, SessionAccess
from app.services.passwords import MAX_PASSWORD_LENGTH
from asyncpg import PostgresError
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from starlette.requests import ClientDisconnect

BROWSER_HOST = "localhost:5173"
BROWSER_ORIGIN = f"http://{BROWSER_HOST}"
LOCAL_HOSTS = {BROWSER_HOST, "127.0.0.1:8000", "localhost:8000"}
COOKIE_NAME = "__Host-yellow_session"
COOKIE_OPTIONS = {"secure": True, "httponly": True, "samesite": "strict", "path": "/"}
MAX_JSON_BODY_BYTES = 16 * 1024
STORE_ERRORS = (SQLAlchemyError, PostgresError, OSError)
router = APIRouter(prefix="/api/auth")
auth = AuthService(engine)
logger = structlog.get_logger(__name__)


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    email: Annotated[str, Field(min_length=1, max_length=254)]
    password: Annotated[SecretStr, Field(min_length=1, max_length=MAX_PASSWORD_LENGTH)]


def unavailable(request: Request) -> HTTPException:
    logger.warning(
        "auth_store_unavailable", correlation_id=str(request.state.correlation_id)
    )
    return HTTPException(
        status.HTTP_503_SERVICE_UNAVAILABLE, "Authentication unavailable"
    )


async def log_denial(request: Request, reason: SecurityReason) -> None:
    try:
        await auth.deny(request.state.correlation_id, reason)
    except STORE_ERRORS:
        logger.warning(
            "auth_denial_audit_unavailable",
            reason=reason.value,
            correlation_id=str(request.state.correlation_id),
        )


async def require_browser_origin(request: Request) -> None:
    if request.headers.getlist("host") != [BROWSER_HOST] or request.headers.getlist(
        "origin"
    ) != [BROWSER_ORIGIN]:
        await log_denial(request, SecurityReason.UNTRUSTED_ORIGIN)
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Request forbidden")


async def require_owner(request: Request) -> SessionAccess:
    """Server authorization for passive status checks."""
    try:
        access = await auth.session(
            request.cookies.get(COOKIE_NAME), request.state.correlation_id
        )
    except STORE_ERRORS:
        raise unavailable(request) from None
    if access is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Sign-in required")
    return access


async def read_owner_json[Payload: BaseModel](
    request: Request, model: type[Payload], *, invalid_detail: str
) -> Payload:
    try:
        if (
            request.headers.get("content-type", "").split(";", 1)[0].lower()
            != "application/json"
        ):
            raise ValueError
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_JSON_BODY_BYTES:
                raise ValueError
            data.extend(chunk)
        return model.model_validate_json(data)
    except (ValidationError, ValueError, ClientDisconnect):
        await log_denial(request, SecurityReason.INVALID_REQUEST)
        raise HTTPException(status.HTTP_400_BAD_REQUEST, invalid_detail) from None


@router.post("/login", dependencies=[Depends(require_browser_origin)], status_code=204)
async def login(request: Request, response: Response) -> None:
    credentials = await read_owner_json(
        request, LoginRequest, invalid_detail="Invalid sign-in request"
    )
    try:
        attempt, token = await auth.login(
            credentials.email,
            credentials.password.get_secret_value(),
            request.cookies.get(COOKIE_NAME),
            request.state.correlation_id,
        )
    except STORE_ERRORS:
        raise unavailable(request) from None
    if attempt.result == AuthResult.THROTTLED:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Try again later",
            headers={"Retry-After": str(attempt.retry_after)},
        )
    if token is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid email or password")
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=int(ABSOLUTE_LIMIT.total_seconds()),
        **COOKIE_OPTIONS,
    )


@router.get("/session")
async def session(
    access: Annotated[SessionAccess, Depends(require_owner)],
) -> dict[str, int]:
    return {"expires_in_ms": access.expires_in_ms}


@router.post("/logout", dependencies=[Depends(require_browser_origin)])
async def logout(request: Request) -> Response:
    try:
        revoked = await auth.logout(
            request.cookies.get(COOKIE_NAME), request.state.correlation_id
        )
    except STORE_ERRORS:
        raise unavailable(request) from None
    response = Response(status_code=204 if revoked else 401)
    response.delete_cookie(COOKIE_NAME, **COOKIE_OPTIONS)
    return response


def prepare_request(request: Request) -> bool:
    request.state.correlation_id = uuid4()
    hosts = request.headers.getlist("host")
    return len(hosts) == 1 and hosts[0] in LOCAL_HOSTS
