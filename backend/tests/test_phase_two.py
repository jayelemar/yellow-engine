import asyncio
import os
import socket
import sys
from collections.abc import AsyncIterator
from hashlib import sha256
from secrets import token_hex
from uuid import uuid4

import pytest
from app.api import auth as api_auth
from app.api import health as api_health
from app.core.config import MigrationSettings, settings
from app.db.urls import local_postgres_url
from app.main import app
from app.models.schema import audit_events, owners
from app.services.auth import AuthResult, AuthService
from app.services.owner_seed import SeedResult, SeedSettings, seed_owner
from app.services.trading import (
    Environment,
    OperationMode,
    read_trading_settings,
    trading_transaction,
)
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

pytestmark = pytest.mark.skipif(
    not os.getenv("PHASE_TWO_TEST_DATABASE"),
    reason="Requires a disposable migrated PostgreSQL database",
)
EMAIL = "phase-two-test@example.com"
PASSWORD = token_hex(5)[:9]
HEADERS = {"Origin": "http://localhost:5173"}
AUTH = "/api/auth"
COOKIE = api_auth.COOKIE_NAME


def seed_settings(email: str = EMAIL, password: str = PASSWORD) -> SeedSettings:
    return SeedSettings(
        _env_file=None, owner_email=SecretStr(email), owner_password=SecretStr(password)
    )


@pytest.fixture
async def databases(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[AsyncEngine, AsyncEngine]]:
    target = os.environ["PHASE_TWO_TEST_DATABASE"]
    runtime_url = local_postgres_url(
        settings.database_url, "DATABASE_URL", "yellow_runtime"
    )
    migration_url = local_postgres_url(
        MigrationSettings().migration_database_url,
        "MIGRATION_DATABASE_URL",
        "yellow_migration",
    )
    assert (
        target.startswith("phase_two_")
        and runtime_url.database == migration_url.database == target
        and (runtime_url.host, runtime_url.port)
        == (migration_url.host, migration_url.port)
    ), "Use dedicated, matching integration-test URLs"
    runtime = create_async_engine(
        runtime_url, hide_parameters=True, pool_size=1, max_overflow=8
    )
    migration = create_async_engine(migration_url, hide_parameters=True)
    monkeypatch.setattr(api_auth, "auth", AuthService(runtime))
    try:
        async with migration.begin() as connection:
            await connection.execute(text("TRUNCATE audit_events, sessions, owners"))
            await connection.execute(
                text("UPDATE auth_throttles SET failures = '{}', locked_until = NULL")
            )
        yield runtime, migration
    finally:
        await runtime.dispose()
        await migration.dispose()


@pytest.fixture
async def seeded(
    databases: tuple[AsyncEngine, AsyncEngine],
) -> tuple[AsyncEngine, AsyncEngine]:
    assert await seed_owner(databases[1], seed_settings()) == SeedResult.CREATED
    return databases


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://localhost:5173"
    ) as client:
        yield client


async def login(client: AsyncClient, *, email: str = EMAIL, password: str = PASSWORD):
    return await client.post(
        AUTH + "/login", headers=HEADERS, json={"email": email, "password": password}
    )


async def audit_rows(database: AsyncEngine):
    async with database.connect() as connection:
        return (await connection.execute(select(audit_events))).all()


async def test_seed_concurrency_repeats_and_safe_conflict(databases, client):
    _, migration = databases
    primary = seed_settings(email=EMAIL.upper())
    competing = seed_settings(email="other@example.com")
    first, second = await asyncio.gather(
        seed_owner(migration, primary), seed_owner(migration, competing)
    )
    assert {first, second} == {SeedResult.CREATED, SeedResult.CONFLICT}
    winning = primary if first == SeedResult.CREATED else competing
    assert await seed_owner(migration, winning) == SeedResult.EXISTS
    assert (
        await seed_owner(
            migration,
            seed_settings(
                email=winning.owner_email.get_secret_value(),
                password="synthetic-new-password",
            ),
        )
        == SeedResult.CONFLICT
    )
    async with migration.connect() as connection:
        owner = (await connection.execute(select(owners))).one()
    assert owner.email == winning.owner_email.get_secret_value().lower()
    assert owner.password_hash.startswith("$argon2id$")
    assert PASSWORD not in owner.password_hash
    assert (await login(client, email=owner.email)).status_code == 204
    rows = await audit_rows(migration)
    assert {row.outcome for row in rows if row.action == "owner_seed"} == {
        "success",
        "already_exists",
        "denied",
    }


@pytest.mark.parametrize(
    ("email", "password"),
    [
        ("", PASSWORD),
        ("invalid-example", PASSWORD),
        (EMAIL, ""),
        (EMAIL, "replace_with_owner_password"),
        (EMAIL, PASSWORD[:-1]),
        (EMAIL, "synthetic-password\nline"),
        (EMAIL, "synthetic-password\rline"),
    ],
)
async def test_invalid_seed_leaves_owner_absent(databases, email, password):
    _, migration = databases
    with pytest.raises(ValueError, match="OWNER_EMAIL") as error:
        await seed_owner(migration, seed_settings(email, password))
    assert PASSWORD not in str(error.value)
    async with migration.connect() as connection:
        assert (await connection.execute(select(owners))).first() is None


async def test_seeded_unicode_password_is_usable(databases, client):
    _, migration = databases
    password = "🌿" * 600
    assert (
        await seed_owner(migration, seed_settings(password=password))
        == SeedResult.CREATED
    )
    assert (await login(client, password=password)).status_code == 204


async def test_seeds_literal_dotenv_password(databases, client, tmp_path, monkeypatch):
    _, migration = databases
    password = "synthetic-${PHASE_TWO_UNDEFINED}-owner-password"
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"OWNER_EMAIL={EMAIL}\n"
        f"OWNER_PASSWORD='{password}'\n"
        "PHASE_TWO_ROLE_PASSWORD=synthetic-database-password\n"
        "MIGRATION_DATABASE_URL=postgresql+asyncpg://yellow_migration:"
        "${PHASE_TWO_ROLE_PASSWORD}@127.0.0.1/phase_two_fixture\n",
        encoding="utf-8",
    )
    for name in (
        "OWNER_EMAIL",
        "OWNER_PASSWORD",
        "MIGRATION_DATABASE_URL",
        "PHASE_TWO_UNDEFINED",
    ):
        monkeypatch.delenv(name, raising=False)

    config = SeedSettings(_env_file=env_file)
    assert config.migration_database_url is not None
    url = local_postgres_url(
        config.migration_database_url, "MIGRATION_DATABASE_URL", "yellow_migration"
    )
    assert url.password == "synthetic-database-password"
    assert await seed_owner(migration, config) == SeedResult.CREATED
    assert (await login(client, password=password)).status_code == 204


async def test_server_boundary_rotation_and_revocation(seeded, client):
    _, migration = seeded
    assert (await client.get(AUTH + "/session")).status_code == 401
    assert (await client.post(AUTH + "/logout", headers=HEADERS)).status_code == 401
    credentials = {"email": EMAIL, "password": PASSWORD}
    for headers in (
        {},
        {"Origin": "http://localhost:5174"},
        {"Origin": "null"},
        {"Origin": HEADERS["Origin"], "Host": "untrusted.example"},
        {"Origin": HEADERS["Origin"], "Host": "["},
        {"Origin": HEADERS["Origin"], "Host": "127.0.0.1:8000"},
        [("Origin", HEADERS["Origin"]), ("Origin", HEADERS["Origin"])],
    ):
        response = await client.post(AUTH + "/login", json=credentials, headers=headers)
        assert response.status_code == 403
        assert "access-control-allow-origin" not in response.headers
    response = await client.post(
        AUTH + "/login", headers=HEADERS, json={"password": PASSWORD}
    )
    assert response.status_code == 400
    assert PASSWORD not in response.text
    assert (await client.get("/openapi.json")).status_code == 404

    first = await login(client)
    assert first.status_code == 204
    assert first.headers["cache-control"] == "no-store"
    cookie_fields = {
        item.strip().lower() for item in first.headers["set-cookie"].split(";")[1:]
    }
    assert {
        "secure",
        "httponly",
        "samesite=strict",
        "path=/",
        "max-age=43200",
    } <= cookie_fields
    assert all(not field.startswith("domain=") for field in cookie_fields)
    old_token = client.cookies[COOKIE]
    assert (await client.get(AUTH + "/session")).status_code == 200

    assert (await login(client)).status_code == 204
    new_token = client.cookies[COOKIE]
    assert new_token != old_token
    assert (
        await client.post(
            AUTH + "/logout", headers={"Origin": "http://untrusted.example"}
        )
    ).status_code == 403
    assert (await client.get(AUTH + "/session")).status_code == 200
    assert (await client.post(AUTH + "/logout", headers=HEADERS)).status_code == 204
    assert client.cookies.get(COOKIE) is None
    for token in (old_token, new_token):
        assert (
            await client.get(AUTH + "/session", headers={"Cookie": f"{COOKIE}={token}"})
        ).status_code == 401

    rows = await audit_rows(migration)
    assert {(row.action, row.outcome) for row in rows} >= {
        ("login", "success"),
        ("authorize", "denied"),
        ("logout", "success"),
        ("logout", "denied"),
    }
    assert {
        "untrusted_host",
        "untrusted_origin",
        "invalid_request",
        "invalid_session",
    } <= {row.details.get("reason") for row in rows}
    assert all(
        row.correlation_id and row.occurred_at.utcoffset().total_seconds() == 0
        for row in rows
    )
    for value in (EMAIL, PASSWORD, old_token, new_token):
        assert value not in repr(rows)


async def test_idle_absolute_expiry_and_passive_status(seeded, client):
    runtime, migration = seeded
    assert (await login(client)).status_code == 204
    token = client.cookies[COOKIE]
    verifier = sha256(token.encode("ascii")).digest()
    async with migration.begin() as connection:
        await connection.execute(
            text(
                "UPDATE sessions SET created_at = now() - interval '1 hour', "
                "last_activity_at = now() - interval '25 minutes'"
            )
        )
        old_activity = await connection.scalar(
            text("SELECT last_activity_at FROM sessions")
        )
        assert (
            await connection.scalar(text("SELECT verifier FROM sessions")) == verifier
        )
    response = await client.get(AUTH + "/session")
    assert 0 < response.json()["expires_in_ms"] <= 5 * 60_000
    async with migration.connect() as connection:
        assert (
            await connection.scalar(text("SELECT last_activity_at FROM sessions"))
            == old_activity
        )

    assert await AuthService(runtime).session(token, uuid4(), touch=True)
    response = await client.get(AUTH + "/session")
    assert response.json()["expires_in_ms"] > 29 * 60_000
    async with migration.begin() as connection:
        await connection.execute(
            text("UPDATE sessions SET last_activity_at = now() - interval '31 minutes'")
        )
    assert (await client.get(AUTH + "/session")).status_code == 401
    assert (await login(client)).status_code == 204
    async with migration.begin() as connection:
        await connection.execute(
            text(
                "UPDATE sessions SET created_at = now() - interval '13 hours' "
                "WHERE revoked_at IS NULL"
            )
        )
    assert (await client.get(AUTH + "/session")).status_code == 401


async def test_concurrent_login_limit_persists_and_recovers(seeded, client):
    _, migration = seeded
    unknown = await login(client, email="unknown@example.com")
    wrong = await login(client, password="wrong-synthetic-password")
    assert (
        unknown.status_code == wrong.status_code == 401
        and unknown.json() == wrong.json()
    )

    responses = await asyncio.gather(
        *(login(client, password="wrong-synthetic-password") for _ in range(5))
    )
    assert sorted(response.status_code for response in responses) == [
        401,
        401,
        429,
        429,
        429,
    ]
    assert all(
        1 <= int(response.headers["Retry-After"]) <= 900
        for response in responses
        if response.status_code == 429
    )
    async with migration.connect() as connection:
        lock = await connection.scalar(
            text("SELECT locked_until FROM auth_throttles WHERE purpose = 'login'")
        )
    assert (await login(client)).status_code == 429
    async with migration.begin() as connection:
        assert (
            await connection.scalar(
                text("SELECT locked_until FROM auth_throttles WHERE purpose = 'login'")
            )
            == lock
        )
        # Advance the stored history and lock together without dropping attempts.
        recorded_failures = await connection.scalar(
            text(
                "UPDATE auth_throttles "
                "SET locked_until = locked_until - interval '16 minutes', "
                "failures = ARRAY ("
                "  SELECT failed_at - interval '16 minutes' "
                "  FROM unnest(failures) WITH ORDINALITY AS prior(failed_at, n) "
                "  ORDER BY n"
                ") WHERE purpose = 'login' RETURNING cardinality(failures)"
            )
        )
        assert recorded_failures == 5
    assert (await login(client, password="wrong-synthetic-password")).status_code == 401
    assert (await login(client)).status_code == 204
    async with migration.connect() as connection:
        assert (
            await connection.scalar(
                text(
                    "SELECT cardinality(failures) FROM auth_throttles "
                    "WHERE purpose = 'login'"
                )
            )
            == 0
        )
    rows = await audit_rows(migration)
    assert (
        len([row for row in rows if row.action == "login" and row.outcome == "denied"])
        == 6
    )
    assert (
        len(
            [
                row
                for row in rows
                if row.action == "login" and row.outcome == "throttled"
            ]
        )
        == 4
    )
    assert EMAIL not in repr(rows) and "wrong-synthetic-password" not in repr(rows)


async def test_reauthentication_is_current_throttled_and_audited(seeded, client):
    runtime, migration = seeded
    service = AuthService(runtime)
    assert (await login(client)).status_code == 204
    token = client.cookies[COOKIE]
    for _ in range(4):
        result = await service.reauthenticate(
            token, "wrong-synthetic-password", uuid4()
        )
        assert result.result == AuthResult.INVALID_CREDENTIALS
    assert (
        await service.reauthenticate(token, "wrong-synthetic-password", uuid4())
    ).result == AuthResult.THROTTLED
    assert (
        await service.reauthenticate(token, PASSWORD, uuid4())
    ).result == AuthResult.THROTTLED
    async with migration.begin() as connection:
        await connection.execute(
            text(
                "UPDATE auth_throttles SET locked_until = now() - interval '1 second', "
                "failures = ARRAY[now() - interval '16 minutes'] "
                "WHERE purpose = 'reauthentication'"
            )
        )
    assert (
        await service.reauthenticate(token, PASSWORD, uuid4())
    ).result == AuthResult.SUCCESS
    assert (await client.post(AUTH + "/logout", headers=HEADERS)).status_code == 204
    assert (
        await service.reauthenticate(token, PASSWORD, uuid4())
    ).result == AuthResult.INVALID_SESSION
    rows = await audit_rows(migration)
    assert {row.outcome for row in rows if row.action == "reauthentication"} == {
        "success",
        "denied",
        "throttled",
    }


async def test_database_connection_failure_is_service_unavailable(monkeypatch, client):
    with socket.socket() as port:
        # Bound without a listener so the OS refuses real TCP connections.
        port.bind(("127.0.0.1", 0))
        endpoint = port.getsockname()[1]
        offline = create_async_engine(
            f"postgresql+asyncpg://yellow_runtime:synthetic"
            f"@127.0.0.1:{endpoint}/phase_two_offline"
        )
        monkeypatch.setattr(api_auth, "auth", AuthService(offline))
        try:
            assert (await client.get(AUTH + "/session")).status_code == 503
            assert (await login(client)).status_code == 503
            assert (
                await client.post(AUTH + "/logout", headers=HEADERS)
            ).status_code == 503
        finally:
            await offline.dispose()


async def test_bad_role_password_has_safe_api_and_seed_errors(monkeypatch, client):
    runtime_url = local_postgres_url(
        settings.database_url, "DATABASE_URL", "yellow_runtime"
    )
    migration_url = local_postgres_url(
        MigrationSettings().migration_database_url,
        "MIGRATION_DATABASE_URL",
        "yellow_migration",
    )
    target = os.environ["PHASE_TWO_TEST_DATABASE"]
    assert runtime_url.database == migration_url.database == target
    invalid_password = "synthetic-invalid-role-password"
    bad_runtime = create_async_engine(
        runtime_url.set(password=invalid_password), hide_parameters=True
    )
    monkeypatch.setattr(api_auth, "auth", AuthService(bad_runtime))
    monkeypatch.setattr(api_health, "engine", bad_runtime)
    try:
        assert (await client.get("/health")).status_code == 200
        ready = await client.get("/ready")
        assert ready.status_code == 503 and ready.json() == {"status": "not ready"}
        for response in (
            await client.get(AUTH + "/session"),
            await login(client),
            await client.post(AUTH + "/logout", headers=HEADERS),
        ):
            assert response.status_code == 503
            assert response.json() == {"detail": "Authentication unavailable"}
    finally:
        await bad_runtime.dispose()

    bad_migration_url = migration_url.set(password=invalid_password)
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "app.services.owner_seed",
        env={
            **os.environ,
            "MIGRATION_DATABASE_URL": bad_migration_url.render_as_string(
                hide_password=False
            ),
            "OWNER_EMAIL": EMAIL,
            "OWNER_PASSWORD": PASSWORD,
        },
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    assert process.returncode == 1 and not stdout
    assert stderr.decode().strip() == (
        "Owner provisioning could not reach or write the migrated database."
    )


async def test_runtime_permissions_audit_and_environment_policies(databases):
    runtime, migration = databases
    async with migration.begin() as connection:
        await connection.execute(
            text(
                "TRUNCATE orders, fills, risk_events, watchlist, market_instruments, "
                "paper_approvals, paper_positions, paper_wallet, paper_journal, "
                "paper_fill_allocations, "
                "live_trades, live_orders, "
                "signals, trade_plans, positions, market_candles, "
                "market_candle_progress, market_observations, "
                "market_pair_status, market_universes, market_worker_status "
                "RESTART IDENTITY"
            )
        )
        instrument = await connection.scalar(
            text(
                "INSERT INTO market_instruments (symbol, base_asset, quote_asset) "
                "VALUES ('TESTUSDT', 'TEST', 'USDT') RETURNING id"
            )
        )
    audit_sql = text(
        "INSERT INTO audit_events "
        "(id, environment, category, action, target, outcome, correlation_id) "
        "VALUES (:id, :environment, :category, "
        "'validation', 'validation', 'success', :id)"
    )
    async with runtime.begin() as connection:
        settings = await read_trading_settings(connection)
        assert (settings.environment, settings.operation_mode) == (
            Environment.PAPER,
            OperationMode.MANUAL,
        )
        assert await connection.scalar(
            text(
                "SELECT NOT (rolsuper OR rolcreatedb OR rolcreaterole "
                "OR rolreplication OR rolbypassrls) "
                "AND NOT EXISTS(SELECT FROM pg_auth_members "
                "WHERE member = pg_roles.oid) "
                "AND NOT has_schema_privilege(current_user, 'public', 'CREATE') "
                "FROM pg_roles WHERE rolname = current_user "
                "AND current_user = 'yellow_runtime'"
            )
        )
        await connection.execute(
            audit_sql, {"id": uuid4(), "environment": None, "category": "security"}
        )
    for statement in (
        "SELECT * FROM audit_events",
        "UPDATE audit_events SET outcome = 'denied'",
        "DELETE FROM audit_events",
        "TRUNCATE audit_events",
        "ALTER TABLE audit_events DISABLE ROW LEVEL SECURITY",
        "UPDATE owners SET email = 'changed@example.com'",
        "CREATE TABLE runtime_cannot_create (id integer)",
        "SET ROLE yellow_migration",
    ):
        async with runtime.begin() as connection:
            with pytest.raises(DBAPIError) as failure:
                await connection.execute(text(statement))
            assert failure.value.orig.sqlstate == "42501"

    async with trading_transaction(runtime, Environment.PAPER) as connection:
        order_id = await connection.scalar(
            text(
                "INSERT INTO orders "
                "(environment, instrument_id, operation_mode, side, state, quantity) "
                "VALUES ('paper', :instrument, 'manual', 'buy', 'pending', "
                "1.000000000000000001) RETURNING id"
            ),
            {"instrument": instrument},
        )
        await connection.execute(
            audit_sql, {"id": uuid4(), "environment": "paper", "category": "order"}
        )
        paper_backend = await connection.scalar(text("SELECT pg_backend_pid()"))

    async with trading_transaction(runtime, Environment.LIVE) as connection:
        assert await connection.scalar(text("SELECT pg_backend_pid()")) == paper_backend
        assert not (await connection.execute(text("SELECT id FROM orders"))).all()
        assert (
            await connection.execute(text("UPDATE orders SET state = 'filled'"))
        ).rowcount == 0
        assert (await connection.execute(text("DELETE FROM orders"))).rowcount == 0
        await connection.execute(
            text(
                "INSERT INTO orders "
                "(environment, instrument_id, operation_mode, side, state, quantity) "
                "VALUES ('live', :instrument, 'manual', 'buy', 'pending', 1)"
            ),
            {"instrument": instrument},
        )
    for statement, parameters, code in (
        (
            "INSERT INTO fills "
            "(environment, order_id, quantity, price, fee_amount, "
            "fee_asset, executed_at) "
            "VALUES ('live', :order_id, 1, 1, 0, 'USDT', now())",
            {"order_id": order_id},
            "23503",
        ),
        ("UPDATE orders SET environment = 'paper'", {}, "42501"),
        (
            audit_sql.text,
            {"id": uuid4(), "environment": "paper", "category": "order"},
            "42501",
        ),
    ):
        async with trading_transaction(runtime, Environment.LIVE) as connection:
            with pytest.raises(DBAPIError) as failure:
                await connection.execute(text(statement), parameters)
            assert failure.value.orig.sqlstate == code
    async with runtime.begin() as connection:
        assert await connection.scalar(text("SELECT pg_backend_pid()")) == paper_backend
        assert not (await connection.execute(text("SELECT id FROM orders"))).all()
        assert (
            await connection.execute(text("UPDATE orders SET state = 'filled'"))
        ).rowcount == 0
        assert (await connection.execute(text("DELETE FROM orders"))).rowcount == 0
        with pytest.raises(DBAPIError) as failure:
            await connection.execute(
                audit_sql, {"id": uuid4(), "environment": "live", "category": "order"}
            )
        assert failure.value.orig.sqlstate == "42501"
    async with trading_transaction(runtime, Environment.PAPER) as connection:
        assert await connection.scalar(text("SELECT state FROM orders")) == "pending"
        assert (
            str(await connection.scalar(text("SELECT quantity FROM orders")))
            == "1.000000000000000001"
        )
    assert {row.environment for row in await audit_rows(migration)} == {None, "paper"}
