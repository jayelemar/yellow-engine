import asyncio
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from app.api import auth as api_auth
from app.api import market_data as api_market_data
from app.core.config import MigrationSettings, settings
from app.db.urls import local_postgres_url
from app.main import app
from app.services.auth import AuthService
from app.services.market_ingestion import Trade
from app.services.market_rules import Candle, Instrument
from app.services.market_store import PublishedPair, market_writer, scanner_status
from app.services.owner_seed import SeedSettings, seed_owner
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, StatementError
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = pytest.mark.skipif(
    not os.getenv("PHASE_TWO_TEST_DATABASE"),
    reason="Requires a disposable migrated PostgreSQL database",
)


@pytest.fixture
async def databases(monkeypatch):
    target = os.environ["PHASE_TWO_TEST_DATABASE"]
    owner_url = local_postgres_url(
        MigrationSettings().migration_database_url,
        "MIGRATION_DATABASE_URL",
        "yellow_migration",
    )
    application_url = local_postgres_url(
        settings.database_url, "DATABASE_URL", "yellow_runtime"
    )
    assert (
        target.startswith("phase_two_")
        and owner_url.database == application_url.database == target
    )
    assert (owner_url.host, owner_url.port) == (
        application_url.host,
        application_url.port,
    )
    migration = create_async_engine(owner_url, hide_parameters=True)
    runtime = create_async_engine(application_url, hide_parameters=True)
    monkeypatch.setattr(api_auth, "auth", AuthService(runtime))
    monkeypatch.setattr(api_market_data, "engine", runtime)
    try:
        async with migration.begin() as db:
            await db.execute(
                text(
                    "TRUNCATE market_universes, market_worker_status, "
                    "market_pair_status, market_candle_progress, market_observations"
                )
            )
        yield runtime, migration
    finally:
        await runtime.dispose()
        await migration.dispose()


@pytest.mark.asyncio
async def test_publication_serializes_and_rolls_back_on_failure(databases):
    engine, _ = databases
    now = datetime.now(UTC)
    pair = PublishedPair(
        symbol="STORAGETESTUSDT",
        base_asset="STORAGETEST",
        average_quote_volume="5000000",
        rank=1,
    )
    async with market_writer(engine) as storage:
        assert storage is not None
        async with market_writer(engine) as second:
            assert second is None
        with pytest.raises(StatementError):
            await storage.publish(now.date(), [pair], {"unserializable": {1}})
        assert await storage.latest_universe() == (None, [])
        assert await asyncio.gather(
            storage.publish(now.date(), [pair], {"complete": True}),
            storage.publish(now.date(), [], {"duplicate": True}),
        ) == [True, False]
        assert not await storage.publish((now - timedelta(days=1)).date(), [], {})
        assert await storage.latest_universe() == (now.date(), [pair])

    async with market_writer(engine) as resumed:
        assert resumed is not None
        assert await resumed.latest_universe() == (now.date(), [pair])


@pytest.mark.asyncio
async def test_runtime_can_store_candles_and_cannot_change_protected_data(databases):
    engine, _ = databases
    now = datetime.now(UTC)
    instrument = Instrument("STORECONTRACTUSDT", "STORECONTRACT", "USDT", True)
    bar_open = 180_000
    amounts = (Decimal("1"),) * 6
    async with market_writer(engine) as storage:
        assert storage is not None
        ids = await storage.instruments([instrument])
        assert await storage.instruments([instrument]) == ids
        identifier = ids[instrument.symbol]
        candle = Candle(bar_open, *amounts)
        await storage.save_candles(identifier, "1m", [candle, candle])
        await storage.save_candle_progress(identifier, "1m", bar_open)
        await storage.save_candle_progress(identifier, "1m", bar_open - 60_000)
        assert (await storage.candle_checkpoints())[identifier] == {"1m": bar_open}
        assert await storage.candle_history(
            identifier, "1m", bar_open, bar_open + 60_000
        ) == [candle]
        assert await storage.publish(now.date(), [], {})

    for statement in (
        "UPDATE market_universes SET evidence = '{}'::jsonb",
        "DELETE FROM market_universes",
        "DELETE FROM market_candles",
        "DELETE FROM market_candle_progress",
        "UPDATE market_instruments SET base_asset = 'UNAUTHORIZED'",
        "UPDATE owners SET email = 'unauthorized@example.com'",
        "DELETE FROM audit_events",
    ):
        with pytest.raises(DBAPIError, match="permission denied"):
            async with engine.begin() as db:
                await db.execute(text(statement))


@pytest.mark.asyncio
async def test_trade_minute_and_checkpoint_commit_together(databases):
    engine, _ = databases
    now = datetime.now(UTC)
    minute = (now - timedelta(minutes=1)).replace(second=0, microsecond=0)
    instrument = Instrument("TRADECHECKUSDT", "TRADECHECK", "USDT", True)
    async with market_writer(engine) as storage:
        assert storage is not None
        identifier = (await storage.instruments([instrument]))[instrument.symbol]
        state = {
            "instrument_id": identifier,
            "utc_date": now.date(),
            "observed_at": now,
            "reason": None,
            "last_trade_id": 100,
        }
        trade = Trade(100, minute, Decimal("2"), Decimal("3"))
        await storage.save_status(
            "connected", now, [state], [], {identifier: {minute: trade}}
        )
        old = Trade(99, minute, Decimal("1"), Decimal("2"))
        await storage.save_trade_observations(identifier, {minute: old})
        with pytest.raises(DBAPIError, match="foreign key constraint"):
            await storage.save_status(
                "connected",
                now,
                [{**state, "last_trade_id": 101}],
                [],
                {
                    1_000_000_000: {
                        minute: Trade(101, minute, Decimal("2"), Decimal("3"))
                    }
                },
            )
        assert (await storage.pair_checkpoints())[identifier] == 100
        async with storage.transaction() as db:
            rows = (
                await db.execute(
                    text(
                        "SELECT observed_minute, trade_id FROM market_observations "
                        "WHERE instrument_id = :instrument ORDER BY observed_minute"
                    ),
                    {"instrument": identifier},
                )
            ).all()
        assert rows == [(minute, 100)]


@pytest.mark.asyncio
async def test_scanner_uses_publication_and_marks_offline_or_incomplete(databases):
    engine, _ = databases
    now = datetime.now(UTC)
    symbol = "STATUSBTCUSDT"
    async with market_writer(engine) as storage:
        assert storage is not None
        ids = await storage.instruments([Instrument(symbol, "BTC", "USDT", True)])
        pair = PublishedPair(
            symbol=symbol, base_asset="BTC", average_quote_volume="6000000", rank=1
        )
        await storage.publish(now.date(), [pair], {})
        row = {
            "instrument_id": ids[symbol],
            "utc_date": now.date(),
            "last_trade_id": 1,
            "observed_at": now,
            "reason": None,
        }
        await storage.save_status("connected", now, [row], [])
        with pytest.raises(DBAPIError, match="foreign key constraint"):
            await storage.save_status(
                "reconnecting", now, [{**row, "instrument_id": 1_000_000_000}], []
            )
        status = await scanner_status(engine, now, frozenset({"BTC"}))
        assert status.connection == "connected"
        assert status.pairs[0].available and status.pairs[0].favorite
        assert not (await scanner_status(engine, now, frozenset())).pairs[0].favorite

        stale = await scanner_status(engine, now + timedelta(seconds=15), frozenset())
        assert stale.connection == "stale"
        assert not stale.pairs[0].available
        assert stale.pairs[0].symbol == symbol
        await storage.save_status("connected", now + timedelta(seconds=30), [row], [])
        pair_stale = await scanner_status(
            engine, now + timedelta(seconds=30), frozenset()
        )
        assert pair_stale.connection == "connected"
        assert pair_stale.pairs[0].reason == "Live market data is stale"

        row["reason"] = "Order book is resynchronizing"
        await storage.save_status("connected", now, [row], [])
        assert (await scanner_status(engine, now, frozenset())).pairs[0].reason == row[
            "reason"
        ]
        delay = await scanner_status(engine, now + timedelta(days=1), frozenset())
        assert delay.refresh_due and delay.pairs[0].symbol == symbol


@pytest.mark.asyncio
async def test_scanner_endpoint_uses_passive_owner_session(databases):
    _, migration = databases
    email, password = "market-test@example.com", "synthetic-market-test-password"
    async with migration.begin() as db:
        await db.execute(text("TRUNCATE audit_events, sessions, owners"))
        await db.execute(
            text("UPDATE auth_throttles SET failures = '{}', locked_until = NULL")
        )
    await seed_owner(
        migration,
        SeedSettings(
            _env_file=None,
            owner_email=SecretStr(email),
            owner_password=SecretStr(password),
        ),
    )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://localhost:5173"
    ) as client:
        path = "/api/market-data"
        assert (await client.get(path)).status_code == 401
        login = await client.post(
            "/api/auth/login",
            headers={"Origin": "http://localhost:5173"},
            json={"email": email, "password": password},
        )
        assert login.status_code == 204
        async with migration.connect() as db:
            previous_activity = await db.scalar(
                text("SELECT last_activity_at FROM sessions")
            )
        status = await client.get(path)
        assert status.status_code == 200 and status.json()["pairs"] == []
        async with migration.begin() as db:
            assert (
                await db.scalar(text("SELECT last_activity_at FROM sessions"))
                == previous_activity
            )
            await db.execute(
                text(
                    "UPDATE sessions SET created_at = now() - interval '31 minutes', "
                    "last_activity_at = now() - interval '31 minutes'"
                )
            )
        assert (await client.get(path)).status_code == 401
        assert (
            await client.post(
                "/api/auth/login",
                headers={"Origin": "http://localhost:5173"},
                json={"email": email, "password": password},
            )
        ).status_code == 204
        async with migration.begin() as db:
            await db.execute(text("UPDATE sessions SET revoked_at = now()"))
        assert (await client.get(path)).status_code == 401
