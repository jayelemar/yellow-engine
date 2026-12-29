"""Start local PostgreSQL and prepare Yellow Engine's owner account."""

import asyncio
import fcntl
import os
import subprocess
import sys
from pathlib import Path

from app.core.config import settings
from app.db.urls import local_postgres_url
from app.services.owner_seed import SeedResult, SeedSettings, run_seed
from asyncpg import PostgresError
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import create_async_engine

BACKEND = Path(__file__).resolve().parents[1]
ROOT = BACKEND.parent
ROLES = ("yellow_migration", "yellow_runtime")
EXAMPLE_DATABASE_PASSWORDS = {
    "replace_with_migration_password",
    "replace_with_runtime_password",
}


class StartupError(RuntimeError):
    """An operator-facing startup failure without credential-bearing details."""


def command(
    args: list[str],
    diagnostic: str,
    *,
    cwd: Path = ROOT,
    stdin: str | None = None,
    env: dict[str, str] | None = None,
) -> str:
    result = subprocess.run(
        args, cwd=cwd, input=stdin, env=env, capture_output=True, text=True, check=False
    )
    if result.returncode:
        raise StartupError(diagnostic)
    return result.stdout.strip()


def local_compose() -> list[str]:
    endpoint = os.environ.get("DOCKER_HOST") or command(
        ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
        "Could not resolve the local Docker context.",
    )
    if not endpoint.startswith("unix:///"):
        raise StartupError("Database startup requires a local Docker Unix socket.")
    return ["docker", "--host", endpoint, "compose"]


def project_urls(seed: SeedSettings) -> tuple[URL, URL]:
    migration = local_postgres_url(
        seed.migration_database_url, "MIGRATION_DATABASE_URL", ROLES[0]
    )
    runtime = local_postgres_url(settings.database_url, "DATABASE_URL", ROLES[1])
    if migration.host != "127.0.0.1" or runtime.host != "127.0.0.1":
        raise StartupError("Database startup requires both URLs to use 127.0.0.1.")
    if any(
        url.port is None or not 1 <= url.port <= 65535 for url in (migration, runtime)
    ):
        raise StartupError("Database startup requires an explicit port in both URLs.")
    if (migration.host, migration.port, migration.database) != (
        runtime.host,
        runtime.port,
        runtime.database,
    ):
        raise StartupError("The migration and runtime URLs must target one database.")
    for url in (migration, runtime):
        password = url.password
        if (
            not password
            or password in EXAMPLE_DATABASE_PASSWORDS
            or any(character in password for character in "\r\n\0")
        ):
            raise StartupError("Set the project database role passwords in .env.")
    return migration, runtime


def start_postgres(compose: list[str], runtime: URL) -> None:
    existing = command(
        [*compose, "ps", "--all", "--quiet", "db"],
        "Could not inspect the local PostgreSQL service.",
    )
    action = ["start"] if existing else ["up", "-d"]
    command(
        [*compose, *action, "--wait", "--wait-timeout", "60", "db"],
        "Could not start PostgreSQL. Check the Docker Compose service status.",
    )
    published = command(
        [*compose, "port", "db", "5432"],
        "Could not verify the loopback PostgreSQL port.",
    )
    if published != f"127.0.0.1:{runtime.port}":
        raise StartupError("The database URLs must match the Compose loopback port.")


def provision_roles(compose: list[str], migration: URL, runtime: URL, sql: str) -> None:
    psql = [
        *compose,
        "exec",
        "-T",
        "db",
        "sh",
        "-c",
        "unset PGHOSTADDR PGSERVICE PGSERVICEFILE\n"
        'PGDATABASE="$POSTGRES_DB" exec psql -XAtq -v ON_ERROR_STOP=1 '
        '-h /var/run/postgresql -p 5432 -U "$POSTGRES_USER" "$@"',
        "sh",
    ]
    database = command(
        psql,
        "Could not verify the local PostgreSQL database.",
        stdin="SELECT current_database();",
    )
    if database != runtime.database:
        raise StartupError("The database URLs must match the Compose database name.")
    command(
        psql, "Could not provision the local application database roles.", stdin=sql
    )
    missing_passwords = command(
        psql,
        "Could not verify the local database role passwords.",
        stdin=(
            "SELECT rolname FROM pg_authid WHERE rolpassword IS NULL "
            "AND rolname IN ('yellow_migration', 'yellow_runtime');"
        ),
    ).splitlines()
    passwords = {ROLES[0]: migration.password, ROLES[1]: runtime.password}
    for role in missing_passwords:
        password = passwords[role]
        assert password is not None
        command(
            [*psql, "-c", f"\\password {role}"],
            "Could not initialize a local database role password.",
            stdin=f"{password}\n{password}\n",
        )


async def initialize_owner(seed: SeedSettings, runtime: URL) -> str:
    engine = create_async_engine(
        runtime, hide_parameters=True, connect_args={"timeout": 5}
    )
    try:
        async with engine.connect() as connection:
            exists = await connection.scalar(
                text("SELECT EXISTS (SELECT 1 FROM owners)")
            )
    finally:
        await engine.dispose()
    if seed.owner_email is None and seed.owner_password is None:
        if exists:
            return "Owner account already exists."
        raise StartupError(
            "Set OWNER_EMAIL and OWNER_PASSWORD in .env to create the owner."
        )

    if (
        seed.owner_password is not None
        and seed.owner_password.get_secret_value() == "replace_with_owner_password"
    ):
        raise StartupError("Replace the example OWNER_PASSWORD in .env before seeding.")
    result = await run_seed(seed)
    if result == SeedResult.CONFLICT:
        raise StartupError(result.value)
    return result.value


def main() -> None:
    try:
        seed = SeedSettings()
        migration, runtime = project_urls(seed)
        compose = local_compose()
        with (BACKEND / "scripts/provision_roles.sql").open() as provision:
            fcntl.flock(provision, fcntl.LOCK_EX)
            start_postgres(compose, runtime)
            provision_roles(compose, migration, runtime, provision.read())
            command(
                [
                    sys.executable,
                    "-m",
                    "alembic",
                    "-c",
                    str(BACKEND / "alembic.ini"),
                    "upgrade",
                    "head",
                ],
                "Could not apply database migrations. Check the local migration login.",
                cwd=BACKEND,
                env=dict(
                    os.environ,
                    MIGRATION_DATABASE_URL=migration.render_as_string(
                        hide_password=False
                    ),
                ),
            )
            print(asyncio.run(initialize_owner(seed, runtime)))
    except (StartupError, ValueError) as error:
        raise SystemExit(str(error)) from None
    except (OSError, SQLAlchemyError, PostgresError):
        raise SystemExit("Could not complete local database startup.") from None


if __name__ == "__main__":
    main()
