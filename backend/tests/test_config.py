import pytest
from app.core.config import Settings
from app.db.urls import local_postgres_url
from pydantic import SecretStr, ValidationError


def test_settings_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "APP_NAME",
        "APP_ENV",
        "APP_DEBUG",
        "APP_HOST",
        "APP_PORT",
        "DATABASE_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    settings = Settings(_env_file=None)

    assert settings.app_name == "Personal Binance Trading"
    assert settings.app_env == "development"
    assert settings.app_debug is False
    assert settings.app_host == "127.0.0.1"
    assert settings.app_port == 8000
    assert settings.database_url is None


def test_settings_accept_environment_values() -> None:
    settings = Settings(
        _env_file=None,
        APP_NAME="Test Trading App",
        APP_ENV="testing",
        APP_DEBUG=True,
        APP_PORT=9000,
    )

    assert settings.app_name == "Test Trading App"
    assert settings.app_env == "testing"
    assert settings.app_debug is True
    assert settings.app_port == 9000


def test_database_url_uses_secret_str() -> None:
    settings = Settings(
        _env_file=None,
        DATABASE_URL="postgresql+asyncpg://user:password@localhost/database",
    )

    assert isinstance(settings.database_url, SecretStr)
    assert "password" not in str(settings.database_url)


def test_invalid_app_environment_is_rejected() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, APP_ENV="invalid")


def test_invalid_app_port_is_rejected() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, APP_PORT=70000)


@pytest.mark.parametrize(
    "value",
    [
        None,
        "synthetic-private-password",
        "postgresql+asyncpg://administrator:synthetic-private-password@127.0.0.1/db",
        "postgresql+asyncpg://yellow_runtime:synthetic-private-password@db.example.com/db",
        "postgresql+asyncpg://yellow_runtime:synthetic-private-password@127.0.0.1/db?host=remote",
    ],
)
def test_rejects_unsafe_database_url_without_disclosing_it(value: str | None) -> None:
    secret = SecretStr(value) if value else None
    with pytest.raises(ValueError, match="DATABASE_URL") as error:
        local_postgres_url(secret, "DATABASE_URL", "yellow_runtime")
    assert "synthetic-private-password" not in str(error.value)
