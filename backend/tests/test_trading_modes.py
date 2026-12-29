"""Phase 3 trading-mode API and persistence tests.

Integration cases require the same disposable, migrated PostgreSQL database as
the Phase 2 tests. All identities and trading rows in this module are synthetic.
"""

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from uuid import uuid4

import pytest
from app import main as api_main
from app.api import auth as api_auth
from app.api import health as api_health
from app.api import trading_modes as api_modes
from app.core.config import MigrationSettings, settings
from app.db.urls import local_postgres_url
from app.main import app
from app.models.schema import audit_events, market_instruments
from app.services import trading_modes
from app.services.auth import AuthService
from app.services.owner_seed import SeedResult, SeedSettings, seed_owner
from app.services.passwords import MAX_PASSWORD_LENGTH
from app.services.trading import Environment, set_trading_environment
from app.services.trading_modes import Reconciliation, TradingModeService
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

pytestmark = pytest.mark.skipif(
    not os.getenv("PHASE_TWO_TEST_DATABASE"),
    reason="Requires a disposable migrated PostgreSQL database",
)

EMAIL = "trading-modes-test@example.com"
PASSWORD = "synthetic-trading-mode-password"
HEADERS = {"Origin": "http://localhost:5173"}
AUTH = "/api/auth"
MODES = "/api/trading-mode"
COOKIE = api_auth.COOKIE_NAME


@pytest.fixture
async def database(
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
    monkeypatch.setattr(
        api_modes,
        "mode_service",
        TradingModeService(runtime, allow_live_automated=True),
    )
    reset_mode = text(
        "INSERT INTO app_settings (id, environment, operation_mode, updated_at) "
        "VALUES (1, 'paper', 'manual', clock_timestamp()) ON CONFLICT (id) "
        "DO UPDATE SET environment = excluded.environment, "
        "operation_mode = excluded.operation_mode, updated_at = excluded.updated_at"
    )
    try:
        async with migration.begin() as connection:
            await connection.execute(text("DELETE FROM orders"))
            await connection.execute(text("DELETE FROM positions"))
            await connection.execute(text("DELETE FROM audit_events"))
            await connection.execute(text("TRUNCATE audit_events, sessions, owners"))
            await connection.execute(
                text("UPDATE auth_throttles SET failures = '{}', locked_until = NULL")
            )
            await connection.execute(reset_mode)
        try:
            yield runtime, migration
        finally:
            async with migration.begin() as connection:
                await connection.execute(reset_mode)
    finally:
        await runtime.dispose()
        await migration.dispose()


@pytest.fixture
async def client(
    database: tuple[AsyncEngine, AsyncEngine],
) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://localhost:5173"
    ) as test_client:
        yield test_client


@pytest.fixture
async def signed_in(client: AsyncClient, database: tuple[AsyncEngine, AsyncEngine]):
    _, migration = database
    assert (
        await seed_owner(
            migration,
            SeedSettings(
                _env_file=None,
                owner_email=SecretStr(EMAIL),
                owner_password=SecretStr(PASSWORD),
            ),
        )
        == SeedResult.CREATED
    )
    login = await client.post(
        AUTH + "/login", headers=HEADERS, json={"email": EMAIL, "password": PASSWORD}
    )
    assert login.status_code == 204
    return client, database


async def current_state(client: AsyncClient) -> dict[str, str]:
    response = await client.get(MODES)
    assert response.status_code == 200
    return response.json()


async def insert_instrument(connection: AsyncConnection) -> int:
    base_asset = f"MODE{uuid4().hex[:16].upper()}"
    result = await connection.execute(
        market_instruments.insert()
        .values(symbol=f"{base_asset}USDT", base_asset=base_asset, quote_asset="USDT")
        .returning(market_instruments.c.id)
    )
    return result.scalar_one()


async def change(client: AsyncClient, state: dict[str, str], **extra):
    return await client.post(
        MODES,
        headers=HEADERS,
        json={
            "environment": state["environment"],
            "operation_mode": state["operation_mode"],
            "expected_revision": state["revision"],
            **extra,
        },
    )


async def test_mode_endpoint_requires_auth_and_post_requires_origin(client):
    assert (await client.get(MODES)).status_code == 401
    response = await client.post(MODES, json={})
    assert response.status_code == 403


async def test_signed_in_owner_post_from_wrong_origin_is_rejected(signed_in):
    client, _ = signed_in
    state = await current_state(client)
    response = await client.post(
        MODES,
        headers={"Origin": "http://localhost:5174"},
        json={
            "environment": "live",
            "operation_mode": "manual",
            "expected_revision": state["revision"],
            "confirmed": True,
        },
    )
    assert response.status_code == 403
    assert (await current_state(client))["environment"] == "paper"


async def test_invalid_session_is_rejected_for_mode_reads_and_changes(client):
    client.cookies.set(COOKIE, "synthetic-invalid-session-token")
    assert (await client.get(MODES)).status_code == 401
    response = await client.post(
        MODES,
        headers=HEADERS,
        json={
            "environment": "paper",
            "operation_mode": "manual",
            "expected_revision": "2026-12-29T00:00:00Z",
            "confirmed": True,
        },
    )
    assert response.status_code == 401


async def test_default_state_has_revision_and_signed_in_status(signed_in):
    client, _ = signed_in
    state = await current_state(client)
    assert state["environment"] == "paper"
    assert state["operation_mode"] == "manual"
    assert isinstance(state["revision"], str) and state["revision"]


@pytest.mark.parametrize(
    ("source", "destination", "allowed"),
    [
        (("paper", "manual"), ("paper", "automated"), True),
        (("paper", "automated"), ("paper", "manual"), True),
        (("live", "manual"), ("live", "automated"), True),
        (("live", "automated"), ("live", "manual"), True),
        (("paper", "manual"), ("live", "manual"), True),
        (("paper", "automated"), ("live", "manual"), True),
        (("live", "manual"), ("paper", "manual"), True),
        (("live", "automated"), ("paper", "manual"), True),
        (("paper", "manual"), ("live", "automated"), False),
        (("paper", "automated"), ("live", "automated"), False),
        (("live", "manual"), ("paper", "automated"), False),
        (("live", "automated"), ("paper", "automated"), False),
        (("paper", "manual"), ("paper", "manual"), True),
        (("paper", "automated"), ("paper", "automated"), True),
        (("live", "manual"), ("live", "manual"), True),
        (("live", "automated"), ("live", "automated"), True),
    ],
)
async def test_transition_table(signed_in, source, destination, allowed):
    client, database = signed_in
    _, migration = database
    # Trigger the service's first-start reset before installing the requested
    # source state for this isolated transition case.
    await current_state(client)
    async with migration.begin() as connection:
        await connection.execute(
            text(
                "UPDATE app_settings SET environment=:environment, "
                "operation_mode=:mode, "
                "updated_at=clock_timestamp() WHERE id=1"
            ),
            {"environment": source[0], "mode": source[1]},
        )
    state = await current_state(client)
    response = await change(
        client,
        {**state, "environment": destination[0], "operation_mode": destination[1]},
        confirmed=True,
        final_confirmation=destination == ("live", "automated"),
        password=PASSWORD if destination == ("live", "automated") else None,
    )
    if allowed:
        assert response.status_code == 200
        assert (
            response.json()["environment"],
            response.json()["operation_mode"],
        ) == destination
    else:
        assert response.status_code in {400, 403, 409}
        assert (await current_state(client))["environment"] == source[0]
        assert (await current_state(client))["operation_mode"] == source[1]


async def test_environment_switch_requires_reconciliation_and_cleared_positions(
    signed_in,
):
    client, database = signed_in
    _, migration = database
    async with migration.begin() as connection:
        instrument_id = await insert_instrument(connection)
        await connection.execute(
            text(
                "INSERT INTO positions (environment, instrument_id, operation_mode, "
                "quantity, average_entry_price) "
                "VALUES ('live', :instrument, 'manual', 1, 1)"
            ),
            {"instrument": instrument_id},
        )
    state = await current_state(client)
    response = await change(
        client,
        {**state, "environment": "live", "operation_mode": "manual"},
        confirmed=True,
    )
    assert response.status_code == 409
    assert (await current_state(client))["environment"] == "paper"


@pytest.mark.parametrize("order_state", ["new", "open"])
async def test_live_pending_orders_block_environment_switch(signed_in, order_state):
    client, database = signed_in
    _, migration = database
    async with migration.begin() as connection:
        instrument = await insert_instrument(connection)
        await connection.execute(
            text(
                "INSERT INTO orders (environment, instrument_id, operation_mode, "
                "side, state, quantity) "
                "VALUES ('live', :instrument, 'manual', 'buy', :state, 1)"
            ),
            {"instrument": instrument, "state": order_state},
        )
    state = await current_state(client)
    response = await change(
        client,
        {**state, "environment": "live", "operation_mode": "manual"},
        confirmed=True,
    )
    assert response.status_code == 409
    assert (await current_state(client))["environment"] == "paper"


async def test_unknown_persisted_order_state_fails_closed(signed_in):
    client, database = signed_in
    _, migration = database
    async with migration.begin() as connection:
        instrument = await insert_instrument(connection)
        await connection.execute(
            text(
                "INSERT INTO orders (environment, instrument_id, operation_mode, "
                "side, state, quantity) "
                "VALUES ('paper', :instrument, 'manual', 'buy', "
                "'exchange_state_not_recognized', 1)"
            ),
            {"instrument": instrument},
        )
    state = await current_state(client)
    response = await change(
        client, {**state, "operation_mode": "automated"}, confirmed=True
    )
    assert response.status_code == 409
    assert (await current_state(client))["operation_mode"] == "manual"


async def test_intra_environment_mode_change_reconciles_and_preserves_positions(
    signed_in,
):
    client, database = signed_in
    _, migration = database
    async with migration.begin() as connection:
        instrument = await insert_instrument(connection)
        await connection.execute(
            text(
                "INSERT INTO positions (environment, instrument_id, operation_mode, "
                "quantity, average_entry_price) "
                "VALUES ('paper', :instrument, 'manual', 1, 1)"
            ),
            {"instrument": instrument},
        )
        await connection.execute(
            text(
                "INSERT INTO orders (environment, instrument_id, operation_mode, "
                "side, state, quantity) "
                "VALUES ('paper', :instrument, 'manual', 'buy', 'new', 1)"
            ),
            {"instrument": instrument},
        )
    state = await current_state(client)
    response = await change(
        client,
        {**state, "operation_mode": "automated"},
        confirmed=True,
    )
    assert response.status_code == 200
    assert response.json()["operation_mode"] == "automated"
    async with migration.connect() as connection:
        assert await connection.scalar(text("SELECT count(*) FROM positions")) == 1
        assert await connection.scalar(text("SELECT count(*) FROM orders")) == 1


async def test_unresolved_mocked_reconciliation_blocks_mode_change(
    signed_in, monkeypatch
):
    client, database = signed_in
    runtime, _ = database

    async def unresolved(connection, environment):
        return Reconciliation(resolved=False)

    monkeypatch.setattr(
        api_modes,
        "mode_service",
        TradingModeService(runtime, allow_live_automated=True, reconcile=unresolved),
    )
    state = await current_state(client)
    response = await change(
        client, {**state, "operation_mode": "automated"}, confirmed=True
    )
    assert response.status_code == 409
    assert (await current_state(client))["operation_mode"] == "manual"


async def test_stale_revision_rejected_and_state_unchanged(signed_in):
    client, _ = signed_in
    state = await current_state(client)
    assert (
        await change(
            client, {**state, "revision": "2000-01-01T00:00:00+00:00"}, confirmed=True
        )
    ).status_code == 409
    assert (await current_state(client))["operation_mode"] == "manual"


async def test_automation_requires_explicit_confirmation(signed_in):
    client, _ = signed_in
    state = await current_state(client)
    response = await change(client, {**state, "operation_mode": "automated"})
    assert response.status_code == 409
    assert (await current_state(client))["operation_mode"] == "manual"


@pytest.mark.parametrize("near_absolute_deadline", [False, True])
async def test_only_committed_mode_change_renews_idle_activity(
    signed_in, near_absolute_deadline
):
    client, (_, migration) = signed_in
    async with migration.begin() as connection:
        await connection.execute(
            text(
                "UPDATE sessions SET created_at = clock_timestamp() - "
                "CASE WHEN :near_absolute THEN interval '11 hours 59 minutes' "
                "ELSE interval '1 hour' END, "
                "last_activity_at = clock_timestamp() - interval '29 minutes'"
            ),
            {"near_absolute": near_absolute_deadline},
        )

    async def session_times():
        async with migration.connect() as connection:
            return (
                await connection.execute(
                    text("SELECT created_at, last_activity_at FROM sessions")
                )
            ).one()

    before = await session_times()
    state = await current_state(client)
    target = {**state, "operation_mode": "automated"}
    assert (await change(client, target)).status_code == 409
    assert (await change(client, state)).status_code == 200
    assert await session_times() == before

    assert (await change(client, target, confirmed=True)).status_code == 200
    after = await session_times()
    assert after.created_at == before.created_at
    assert after.last_activity_at > before.last_activity_at
    remaining = (await client.get(AUTH + "/session")).json()["expires_in_ms"]
    if near_absolute_deadline:
        assert 0 < remaining <= 60_000
    else:
        assert remaining > 29 * 60_000


async def test_environment_switch_requires_explicit_confirmation(signed_in):
    client, _ = signed_in
    state = await current_state(client)
    response = await change(
        client, {**state, "environment": "live", "operation_mode": "manual"}
    )
    assert response.status_code == 409
    assert (await current_state(client))["environment"] == "paper"


async def test_concurrent_changes_with_same_revision_have_single_winner(signed_in):
    client, _ = signed_in
    state = await current_state(client)

    async def submit():
        return await change(
            client, {**state, "operation_mode": "automated"}, confirmed=True
        )

    results = await asyncio.gather(submit(), submit())
    assert sorted(response.status_code for response in results) == [200, 409]


async def test_runtime_settings_update_is_limited_to_mode_columns(signed_in):
    _, database = signed_in
    runtime, _ = database
    async with runtime.connect() as connection:
        allowed = await connection.scalar(
            text(
                "SELECT has_column_privilege(current_user, 'app_settings', "
                "'operation_mode', 'UPDATE')"
            )
        )
        disallowed = await connection.scalar(
            text(
                "SELECT has_column_privilege(current_user, 'app_settings', "
                "'id', 'UPDATE')"
            )
        )
    assert allowed and not disallowed


async def test_live_automated_requires_password_and_final_confirmation(signed_in):
    client, database = signed_in
    _, migration = database
    async with migration.begin() as connection:
        await connection.execute(
            text("UPDATE app_settings SET environment='live' WHERE id=1")
        )
    state = await current_state(client)
    destination = {**state, "operation_mode": "automated"}
    assert (
        await change(client, destination, confirmed=True, final_confirmation=True)
    ).status_code == 403
    state = await current_state(client)
    assert (
        await change(
            client,
            {**state, "operation_mode": "automated"},
            confirmed=True,
            final_confirmation=True,
            password="synthetic-wrong-password",
        )
    ).status_code == 403
    state = await current_state(client)
    assert (
        await change(
            client,
            {**state, "operation_mode": "automated"},
            confirmed=True,
            final_confirmation=False,
            password=PASSWORD,
        )
    ).status_code == 409
    state = await current_state(client)
    success = await change(
        client,
        {**state, "operation_mode": "automated"},
        confirmed=True,
        final_confirmation=True,
        password=PASSWORD,
    )
    assert success.status_code == 200


async def test_live_automation_reauth_throttle_returns_retry_after(signed_in):
    client, _ = signed_in
    state = await current_state(client)
    live = await change(
        client,
        {**state, "environment": "live", "operation_mode": "manual"},
        confirmed=True,
    )
    assert live.status_code == 200
    token = client.cookies[COOKIE]
    service = api_modes.mode_service.auth
    for _ in range(5):
        await service.reauthenticate(token, "synthetic-throttled-password", uuid4())
    state = await current_state(client)
    response = await change(
        client,
        {**state, "operation_mode": "automated"},
        confirmed=True,
        final_confirmation=True,
        password=PASSWORD,
    )
    assert response.status_code == 429
    assert 1 <= int(response.headers["Retry-After"]) <= 900
    assert (await current_state(client))["operation_mode"] == "manual"


async def test_normal_api_keeps_live_automated_locked(monkeypatch, signed_in):
    client, database = signed_in
    runtime, _ = database
    monkeypatch.setattr(api_modes, "mode_service", TradingModeService(runtime))
    async with database[1].begin() as connection:
        await connection.execute(
            text("UPDATE app_settings SET environment='live' WHERE id=1")
        )
    state = await current_state(client)
    response = await change(
        client,
        {**state, "operation_mode": "automated"},
        confirmed=True,
        final_confirmation=True,
        password=PASSWORD,
    )
    assert response.status_code == 403
    assert (await current_state(client))["operation_mode"] == "manual"


async def test_invalid_payload_does_not_echo_password(signed_in):
    client, _ = signed_in
    secret = "synthetic-never-echo-this-password"
    for payload in (
        {
            "environment": "paper",
            "operation_mode": "manual",
            "expected_revision": "x",
            "extra": True,
            "password": secret,
        },
        {
            "environment": "production",
            "operation_mode": "automated",
            "expected_revision": "x",
            "password": secret,
        },
        {
            "environment": "live",
            "operation_mode": "automated",
            "expected_revision": "x",
            "password": "x" * (MAX_PASSWORD_LENGTH + 1),
        },
    ):
        response = await client.post(MODES, headers=HEADERS, json=payload)
        assert response.status_code == 400
        assert secret not in response.text


async def test_restart_restores_environment_and_forces_manual(signed_in, monkeypatch):
    client, database = signed_in
    runtime, _ = database
    async with database[1].begin() as connection:
        await connection.execute(
            text(
                "UPDATE app_settings SET environment='live', "
                "operation_mode='automated' WHERE id=1"
            )
        )
    service = TradingModeService(runtime, allow_live_automated=True)
    await service.reset_on_startup()
    state = await current_state(client)
    assert (state["environment"], state["operation_mode"]) == ("live", "manual")


async def test_denied_mode_change_has_exact_audit_event(signed_in):
    client, database = signed_in
    _, migration = database
    state = await current_state(client)
    response = await change(
        client,
        {**state, "environment": "live", "operation_mode": "manual"},
    )
    assert response.status_code == 409
    async with migration.connect() as connection:
        row = (
            await connection.execute(
                select(audit_events)
                .where(audit_events.c.category == "mode")
                .order_by(audit_events.c.occurred_at.desc())
                .limit(1)
            )
        ).one()
    assert (row.action, row.outcome, row.target, row.environment) == (
        "change_trading_mode",
        "denied",
        "trading_settings",
        "paper",
    )
    assert row.details["reason"] == "confirmation_required"
    assert row.details["from"] == "paper manual"
    assert row.details["to"] == "live manual"


async def test_startup_reset_has_exact_audit_event(signed_in):
    _, database = signed_in
    runtime, migration = database
    async with migration.begin() as connection:
        await connection.execute(
            text(
                "UPDATE app_settings SET environment='live', "
                "operation_mode='automated' WHERE id=1"
            )
        )
    await TradingModeService(runtime, allow_live_automated=True).reset_on_startup()
    async with migration.connect() as connection:
        row = (
            await connection.execute(
                select(audit_events)
                .where(audit_events.c.category == "mode")
                .order_by(audit_events.c.occurred_at.desc())
                .limit(1)
            )
        ).one()
    assert (row.action, row.outcome, row.target, row.environment, row.actor_id) == (
        "reset_trading_mode",
        "success",
        "trading_settings",
        "live",
        None,
    )
    assert row.details == {"from": "live automated", "to": "live manual"}


async def test_status_read_waits_for_in_progress_mode_writer(signed_in):
    client, database = signed_in
    _, migration = database
    # Initialize lazy startup first; the GET below must observe the writer's
    # committed state rather than perform first-start work itself.
    assert (await current_state(client))["environment"] == "paper"
    writer = await migration.connect()
    transaction = await writer.begin()
    reader_task = None
    try:
        writer_pid = await writer.scalar(text("SELECT pg_backend_pid()"))
        await writer.execute(
            text("UPDATE app_settings SET environment='live' WHERE id=1")
        )
        reader_task = asyncio.create_task(client.get(MODES))

        async def reader_is_blocked() -> None:
            while True:
                async with migration.connect() as observer:
                    blocked = await observer.scalar(
                        text(
                            "SELECT EXISTS ("
                            "SELECT 1 FROM pg_stat_activity "
                            "WHERE datname = current_database() "
                            "AND usename = 'yellow_runtime' "
                            "AND :writer_pid = ANY(pg_blocking_pids(pid))"
                            ")"
                        ),
                        {"writer_pid": writer_pid},
                    )
                if blocked:
                    return
                assert not reader_task.done(), "Status returned before commit"
                await asyncio.sleep(0.01)

        await asyncio.wait_for(reader_is_blocked(), timeout=5)
        await transaction.commit()
        response = await asyncio.wait_for(reader_task, timeout=5)
        assert response.status_code == 200
        assert response.json()["environment"] == "live"
    finally:
        if reader_task is not None and not reader_task.done():
            reader_task.cancel()
            await asyncio.gather(reader_task, return_exceptions=True)
        if transaction.is_active:
            await transaction.rollback()
        await writer.close()


async def test_locked_startup_keeps_health_probes_available(signed_in, monkeypatch):
    client, (runtime, migration) = signed_in
    monkeypatch.setattr(api_health, "engine", runtime)
    async with migration.begin() as writer:
        await writer.execute(
            text(
                "UPDATE app_settings SET environment='live', "
                "operation_mode='automated' WHERE id=1"
            )
        )
        await asyncio.wait_for(api_modes.initialize_trading_mode(), timeout=3)
        assert (await client.get("/health")).status_code == 200
        assert (await client.get("/ready")).status_code == 200
        assert (await client.get(MODES)).status_code == 503
    state = await current_state(client)
    assert (state["environment"], state["operation_mode"]) == ("live", "manual")


async def test_slow_startup_query_times_out_and_retries(signed_in, monkeypatch):
    client, (runtime, migration) = signed_in
    monkeypatch.setattr(api_main, "engine", runtime)
    monkeypatch.setattr(api_health, "engine", runtime)
    async with migration.begin() as connection:
        await connection.execute(
            text(
                "UPDATE app_settings SET environment='live', "
                "operation_mode='automated' WHERE id=1"
            )
        )

    slow_query = True
    real_audit = trading_modes.audit_mode

    async def slow_audit(connection, *args, **kwargs):
        if slow_query:
            await connection.execute(text("SELECT pg_sleep(5)"))
        return await real_audit(connection, *args, **kwargs)

    monkeypatch.setattr(trading_modes, "audit_mode", slow_audit)
    async with AsyncExitStack() as stack:
        await asyncio.wait_for(
            stack.enter_async_context(app.router.lifespan_context(app)), timeout=4
        )
        assert (await client.get("/health")).status_code == 200
        assert (await client.get("/ready")).status_code == 200
        async with migration.connect() as connection:
            assert (
                await connection.scalar(
                    text("SELECT operation_mode FROM app_settings WHERE id=1")
                )
                == "automated"
            )
        assert (await asyncio.wait_for(client.get(MODES), timeout=4)).status_code == 503
        slow_query = False
        state = await current_state(client)
        assert (state["environment"], state["operation_mode"]) == ("live", "manual")


async def test_probes_are_served_while_startup_cancellation_cleans_up(
    signed_in, monkeypatch
):
    client, (runtime, migration) = signed_in
    monkeypatch.setattr(api_main, "engine", runtime)
    monkeypatch.setattr(api_health, "engine", runtime)
    async with migration.begin() as connection:
        await connection.execute(
            text("UPDATE app_settings SET operation_mode='automated' WHERE id=1")
        )

    cleanup_started = asyncio.Event()
    release_cleanup = asyncio.Event()
    real_audit = trading_modes.audit_mode

    async def delayed_cleanup(connection, *args, **kwargs):
        if not release_cleanup.is_set():
            try:
                await release_cleanup.wait()
            finally:
                cleanup_started.set()
                await release_cleanup.wait()
        return await real_audit(connection, *args, **kwargs)

    monkeypatch.setattr(trading_modes, "audit_mode", delayed_cleanup)
    async with AsyncExitStack() as stack:
        try:
            await asyncio.wait_for(
                stack.enter_async_context(app.router.lifespan_context(app)), timeout=3
            )
            await asyncio.wait_for(cleanup_started.wait(), timeout=1)
            assert (await client.get("/health")).status_code == 200
            assert (await client.get("/ready")).status_code == 200
            async with migration.connect() as connection:
                assert (
                    await connection.scalar(
                        text("SELECT operation_mode FROM app_settings WHERE id=1")
                    )
                    == "automated"
                )
            assert (
                await asyncio.wait_for(client.get(MODES), timeout=3)
            ).status_code == (503)
        finally:
            release_cleanup.set()
        assert (await current_state(client))["operation_mode"] == "manual"


async def test_missing_settings_blocks_reads_and_posts_then_recovers(signed_in):
    client, database = signed_in
    _, migration = database
    async with migration.begin() as connection:
        await connection.execute(text("DELETE FROM app_settings WHERE id=1"))
    assert (await client.get(MODES)).status_code == 503
    failed_post = await client.post(
        MODES,
        headers=HEADERS,
        json={
            "environment": "live",
            "operation_mode": "manual",
            "expected_revision": "2026-12-29T00:00:00Z",
            "confirmed": True,
        },
    )
    assert failed_post.status_code == 503
    async with migration.begin() as connection:
        await connection.execute(
            text(
                "INSERT INTO app_settings "
                "(id, environment, operation_mode, updated_at) "
                "VALUES (1, 'live', 'automated', clock_timestamp())"
            )
        )
    recovered = await client.get(MODES)
    assert recovered.status_code == 200
    assert (recovered.json()["environment"], recovered.json()["operation_mode"]) == (
        "live",
        "manual",
    )


async def test_audit_failure_rolls_back_mode_change(signed_in, monkeypatch):
    client, (_, migration) = signed_in

    async def fail_audit(*args, **kwargs):
        raise OSError("synthetic audit failure")

    monkeypatch.setattr("app.services.trading_modes.audit_mode", fail_audit)
    state = await current_state(client)
    activity_query = text("SELECT last_activity_at FROM sessions")
    async with migration.connect() as connection:
        before = await connection.scalar(activity_query)
    response = await change(
        client, {**state, "operation_mode": "automated"}, confirmed=True
    )
    assert response.status_code == 503
    assert (await current_state(client))["operation_mode"] == "manual"
    async with migration.connect() as connection:
        assert await connection.scalar(activity_query) == before


async def test_audit_records_success_and_denial_without_credentials(signed_in):
    client, database = signed_in
    _, migration = database
    state = await current_state(client)
    response = await change(
        client, {**state, "operation_mode": "automated"}, confirmed=True
    )
    assert response.status_code == 200
    async with migration.connect() as connection:
        rows = (await connection.execute(select(audit_events))).all()
    assert any(
        row.action == "change_trading_mode" and row.outcome == "success" for row in rows
    )
    assert PASSWORD not in repr(rows)
    assert EMAIL not in repr(rows)


async def test_order_and_position_rows_remain_environment_isolated(signed_in):
    client, database = signed_in
    _, migration = database
    async with migration.begin() as connection:
        instrument = await insert_instrument(connection)
        await connection.execute(
            text(
                "INSERT INTO positions (environment, instrument_id, "
                "operation_mode, quantity, average_entry_price) "
                "VALUES ('paper', :instrument, 'manual', 1, 1), "
                "('live', :instrument, 'manual', 1, 1)"
            ),
            {"instrument": instrument},
        )
        await connection.execute(
            text(
                "INSERT INTO orders (environment, instrument_id, operation_mode, "
                "side, state, quantity) "
                "VALUES ('paper', :instrument, 'manual', 'buy', 'new', 1), "
                "('live', :instrument, 'manual', 'buy', 'new', 1)"
            ),
            {"instrument": instrument},
        )
    runtime = api_modes.mode_service.database
    async with runtime.begin() as connection:
        await set_trading_environment(connection, Environment.PAPER)
        assert await connection.scalar(text("SELECT count(*) FROM positions")) == 1
        assert await connection.scalar(text("SELECT count(*) FROM orders")) == 1
        await set_trading_environment(connection, Environment.LIVE)
        assert await connection.scalar(text("SELECT count(*) FROM positions")) == 1
        assert await connection.scalar(text("SELECT count(*) FROM orders")) == 1
    assert (await current_state(client))["environment"] == "paper"


async def test_service_failure_is_unavailable(monkeypatch, signed_in):
    client, _ = signed_in

    async def unavailable(*args, **kwargs):
        raise OSError("synthetic store failure")

    monkeypatch.setattr(api_modes.mode_service, "read", unavailable)
    response = await client.get(MODES)
    assert response.status_code == 503
    assert "synthetic store failure" not in response.text
