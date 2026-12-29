from pydantic import SecretStr
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError


def local_postgres_url(secret: SecretStr | None, variable: str, role: str) -> URL:
    if secret is not None:
        try:
            url = make_url(secret.get_secret_value())
            if (
                url.drivername == "postgresql+asyncpg"
                and url.username == role
                and url.host in {"127.0.0.1", "::1", "localhost"}
                and url.database
                and not url.query
            ):
                return url
        except (ArgumentError, ValueError):
            pass
    raise ValueError(f"{variable} must be a local PostgreSQL URL for {role}.")
