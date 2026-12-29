from anyio import CapacityLimiter, to_thread
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from email_validator import EmailNotValidError, validate_email

MAX_PASSWORD_LENGTH = 1024
_MIN_SEED_PASSWORD_LENGTH = 15
_hasher = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=4)
_password_workers = CapacityLimiter(2)
# A valid Argon2id hash with the same cost as a provisioned password.
_DUMMY_HASH = (
    "$argon2id$v=19$m=65536,t=3,p=4$MDEyMzQ1Njc4OWFiY2RlZg"
    "$MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY"
)


def normalize_email(value: str) -> str | None:
    try:
        email = validate_email(
            value.strip(), check_deliverability=False, allow_smtputf8=False
        ).ascii_email
    except EmailNotValidError:
        return None
    return email.lower() if email else None


def valid_seed_password(value: str) -> bool:
    return (
        _MIN_SEED_PASSWORD_LENGTH <= len(value) <= MAX_PASSWORD_LENGTH
        and bool(value.strip())
        and "\r" not in value
        and "\n" not in value
        and value != "replace_with_owner_password"
    )


async def hash_password(value: str) -> str:
    return await to_thread.run_sync(_hasher.hash, value, limiter=_password_workers)


def _verify(encoded: str, value: str) -> bool:
    try:
        return _hasher.verify(encoded, value)
    except (VerificationError, InvalidHashError):
        return False


async def verify_password(encoded: str | None, value: str) -> bool:
    if not 1 <= len(value) <= MAX_PASSWORD_LENGTH:
        return False
    matched = await to_thread.run_sync(
        _verify, encoded or _DUMMY_HASH, value, limiter=_password_workers
    )
    return encoded is not None and matched
