import asyncio
from collections.abc import Callable
from enum import StrEnum
from os import PathLike
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.core.config import MigrationSettings, Settings
from app.db.urls import local_postgres_url
from app.models.schema import owners
from app.services.audit import (
    SecurityAction,
    SecurityOutcome,
    SecurityReason,
    audit_security,
)
from app.services.passwords import (
    MAX_PASSWORD_LENGTH,
    MIN_SEED_PASSWORD_LENGTH,
    hash_password,
    normalize_email,
    valid_seed_password,
    verify_password,
)
from asyncpg import PostgresError
from dotenv import dotenv_values
from pydantic import SecretStr, ValidationError
from pydantic_settings import (
    BaseSettings,
    DotEnvSettingsSource,
    PydanticBaseSettingsSource,
)
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

_INVALID_SEED_CREDENTIALS = (
    "Set a valid OWNER_EMAIL and an OWNER_PASSWORD of "
    f"{MIN_SEED_PASSWORD_LENGTH}–{MAX_PASSWORD_LENGTH} characters "
    "without line breaks."
)


class SeedSettings(MigrationSettings):
    model_config = Settings.model_config

    owner_email: SecretStr | None = None
    owner_password: SecretStr | None = None

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[Callable[[], dict[str, Any]], ...]:
        assert isinstance(dotenv_settings, DotEnvSettingsSource)

        def seed_dotenv() -> dict[str, Any]:
            values = dotenv_settings()
            owner_fields = {"owner_email", "owner_password"}
            for field in owner_fields:
                values.pop(field, None)

            files = dotenv_settings.env_file
            if isinstance(files, (str, PathLike)):
                files = (files,)
            for filename in files or ():
                path = Path(filename).expanduser()
                if not path.is_file():
                    continue
                literal_values = dotenv_values(
                    path, encoding=dotenv_settings.env_file_encoding, interpolate=False
                )
                for key, value in literal_values.items():
                    field = key.lower()
                    if field in owner_fields:
                        values.pop(field, None)
                        if value is not None:
                            values[field] = value
            return values

        return init_settings, env_settings, seed_dotenv, file_secret_settings


class SeedResult(StrEnum):
    CREATED = "Owner account created."
    EXISTS = "Owner account already exists."
    CONFLICT = "Owner account already exists with different credentials."


def seed_credentials(config: SeedSettings) -> tuple[str, str]:
    email = (
        normalize_email(config.owner_email.get_secret_value())
        if config.owner_email
        else None
    )
    password = config.owner_password.get_secret_value() if config.owner_password else ""
    if not email or not valid_seed_password(password):
        raise ValueError(_INVALID_SEED_CREDENTIALS)
    return email, password


async def seed_owner(database: AsyncEngine, config: SeedSettings) -> SeedResult:
    email, password = seed_credentials(config)
    correlation_id = uuid4()
    encoded = await hash_password(password)
    async with database.begin() as connection:
        result = await connection.execute(
            insert(owners)
            .values(id=1, email=email, password_hash=encoded)
            .on_conflict_do_nothing(index_elements=[owners.c.id])
            .returning(owners.c.id)
        )
        created = result.scalar_one_or_none()
        if created is not None:
            await audit_security(
                connection,
                SecurityAction.SEED,
                SecurityOutcome.SUCCESS,
                correlation_id,
                actor_id=created,
            )
            return SeedResult.CREATED

        stored = (
            await connection.execute(
                select(owners.c.email, owners.c.password_hash).where(owners.c.id == 1)
            )
        ).one()
        matches = email == stored.email and await verify_password(
            stored.password_hash, password
        )
        await audit_security(
            connection,
            SecurityAction.SEED,
            SecurityOutcome.ALREADY_EXISTS if matches else SecurityOutcome.DENIED,
            correlation_id,
            actor_id=1,
            reason=None if matches else SecurityReason.CREDENTIALS_DIFFER,
        )
        return SeedResult.EXISTS if matches else SeedResult.CONFLICT


async def run_seed(config: SeedSettings) -> SeedResult:
    database = create_async_engine(
        local_postgres_url(
            config.migration_database_url, "MIGRATION_DATABASE_URL", "yellow_migration"
        ),
        hide_parameters=True,
        connect_args={"timeout": 5},
    )
    try:
        return await seed_owner(database, config)
    finally:
        await database.dispose()


def main() -> None:
    try:
        config = SeedSettings()
        seed_credentials(config)
    except (ValidationError, ValueError):
        raise SystemExit(_INVALID_SEED_CREDENTIALS) from None
    if config.migration_database_url is None:
        raise SystemExit("MIGRATION_DATABASE_URL is required for owner provisioning.")
    try:
        result = asyncio.run(run_seed(config))
    except (SQLAlchemyError, PostgresError, OSError, ValueError, ImportError):
        raise SystemExit(
            "Owner provisioning could not reach or write the migrated database."
        ) from None
    print(result.value)
    if result == SeedResult.CONFLICT:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
