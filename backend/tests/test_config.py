import pytest
from app.core.config import Settings
from pydantic import SecretStr, ValidationError


def test_settings_defaults() -> None:
    settings = Settings(_env_file=None)

    assert settings.app_name == "Personal Binance Trading"
    assert settings.app_env == "development"
    assert settings.app_debug is False
    assert settings.app_host == "0.0.0.0"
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
