from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[3]
ENV_FILE = PROJECT_ROOT / ".env"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        hide_input_in_errors=True,
    )

    database_url: SecretStr | None = None
    app_name: str = "Personal Binance Trading"
    app_env: Literal["development", "testing", "production"] = "development"
    app_debug: bool = False
    app_host: str = "127.0.0.1"
    app_port: int = Field(default=8000, ge=1, le=65535)
    binance_spot_target: Literal["disabled", "testnet", "production"] = "disabled"
    binance_testnet_api_key: SecretStr | None = None
    binance_testnet_api_secret: SecretStr | None = None
    binance_spot_api_key: SecretStr | None = None
    binance_spot_api_secret: SecretStr | None = None


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()


class MigrationSettings(BaseSettings):
    model_config = Settings.model_config

    migration_database_url: SecretStr | None = None
