import asyncio
import os
from datetime import UTC, datetime, timedelta

import pytest
from app.api import opportunities as api
from app.api import trading_modes as api_modes
from app.services.market_store import market_writer
from app.services.trading import Environment, set_trading_environment
from app.services.trading_modes import TradingModeService
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_phase_two
from scanner_fixtures import fixture_worker, refresh_quotes
from test_phase_two import HEADERS, login

client = test_phase_two.client
databases = test_phase_two.databases
seeded = test_phase_two.seeded

pytestmark = pytest.mark.skipif(
    not os.getenv("PHASE_TWO_TEST_DATABASE"), reason="Requires disposable PostgreSQL"
)
PATH = "/api/market-data/opportunities"
NOW = datetime(2026, 12, 30, 8, 1, tzinfo=UTC)
RESET_MODE = text(
    "UPDATE app_settings SET environment='paper', operation_mode='manual', "
    "updated_at=clock_timestamp()"
)


@pytest.fixture
async def scanner_db(seeded, monkeypatch):
    runtime, migration = seeded
    monkeypatch.setattr(api, "engine", runtime)
    monkeypatch.setattr(api_modes, "mode_service", TradingModeService(runtime))
    async with migration.begin() as db:
        await db.execute(
            text(
                "TRUNCATE signals, trade_plans, orders, fills, positions, risk_events, "
                "paper_approvals, paper_positions, paper_journal, paper_wallet, "
                "paper_fill_allocations, "
                "market_universes, "
                "market_worker_status, market_pair_status, market_candle_progress, "
                "market_observations, market_candles"
            )
        )
        await db.execute(RESET_MODE)
    yield runtime, migration
    async with migration.begin() as db:
        await db.execute(RESET_MODE)


async def counts(engine):
    async with engine.connect() as db:
        return (
            await db.execute(
                text("""
            SELECT (SELECT count(*) FROM signals),
                   (SELECT count(*) FROM trade_plans),
                   (SELECT count(*) FROM audit_events WHERE category='decision'),
                   (SELECT count(*) FROM orders),
                   (SELECT count(*) FROM fills),
                   (SELECT count(*) FROM positions)
        """)
            )
        ).one()


async def switch_live(client):
    revision = (await client.get("/api/trading-mode")).json()["revision"]
    return await client.post(
        "/api/trading-mode",
        headers=HEADERS,
        json={
            "environment": "live",
            "operation_mode": "manual",
            "expected_revision": revision,
            "confirmed": True,
        },
    )


async def test_worker_replay_current_expired_recovered_and_isolated(
    scanner_db, client, monkeypatch
):
    runtime, migration = scanner_db
    now = NOW
    clock = lambda: now  # noqa: E731
    monkeypatch.setattr(api, "utc_now", clock)
    assert (await client.get(PATH)).status_code == 401
    assert (await client.get(f"{PATH}/1")).status_code == 401
    assert (await login(client)).status_code == 204

    async with market_writer(runtime) as writer:
        worker = await fixture_worker(writer, clock)
        await worker.persist_snapshot(writer)
        snapshot = (await client.get(PATH)).json()
        assert snapshot["environment"] == "paper"
        assert (
            snapshot["mode_revision"]
            == (await client.get("/api/trading-mode")).json()["revision"]
        )
        assert snapshot["regime"]["state"] == "normal"
        assert len(snapshot["opportunities"]) == 12
        ready = [row for row in snapshot["opportunities"] if row["state"] == "ready"]
        assert {row["strategy"] for row in ready} == {
            "trend_following",
            "breakout",
            "mean_reversion",
        }
        assert [row["rank"] for row in ready] == list(range(1, len(ready) + 1))
        assert all(isinstance(row["score"], str) for row in ready)
        assert await counts(migration) == (12, len(ready), len(ready), 0, 0, 0)
        opportunity = next(row for row in ready if row["symbol"] == "BTCUSDT")
        detail_url = f"{PATH}/{opportunity['id']}"
        async with migration.connect() as db:
            activity = await db.scalar(text("SELECT last_activity_at FROM sessions"))
        detail = (await client.get(detail_url)).json()
        assert detail["market_snapshot_at"] == snapshot["market_snapshot_at"]
        assert detail["evidence"]["timeframes"].keys() == {"4h", "1h", "15m"}
        assert detail["evidence"]["decision"]["plan"]["reference"] == "101.144"
        assert detail["evidence"]["decision"]["plan"]["net_target_profit"]
        async with migration.connect() as db:
            assert (
                await db.scalar(text("SELECT last_activity_at FROM sessions"))
                == activity
            )
        assert (await client.get(f"{PATH}/bad")).status_code == 422
        assert (await client.get(f"{PATH}/9999999999999999999")).status_code == 404
        await worker.persist_snapshot(writer)
        replay = (await client.get(PATH)).json()
        assert replay["risk_publication_id"] > snapshot["risk_publication_id"]
        for payload in (snapshot, replay):
            payload.pop("risk_publication_id")
            for row in payload["opportunities"]:
                row.pop("risk_publication_id")
                row.pop("risk_proposal_revision")
        assert replay == snapshot
        assert await counts(migration) == (12, len(ready), len(ready), 0, 0, 0)

        now += timedelta(seconds=16)
        stale = (await client.get(detail_url)).json()
        assert stale["opportunity"]["reason"] == "snapshot_stale"
        assert stale["opportunity"]["rank"] is None
        assert stale["market_snapshot_at"] == detail["market_snapshot_at"]
        assert stale["server_time"] != detail["server_time"]
        assert stale["regime"]["state"] == "unavailable"
        assert stale["evidence"]["regime"]["state"] == "normal"
        assert (
            stale["evidence"]["decision"]["plan"]
            == detail["evidence"]["decision"]["plan"]
        )

        refresh_quotes(worker, now)
        assert worker.feed is not None
        worker.feed.pairs["BTCUSDT"].ticker_price += 1
        await worker.persist_snapshot(writer)
        invalid = (await client.get(detail_url)).json()
        assert invalid["opportunity"]["reason"] == "price_drift"
        assert invalid["opportunity"]["rank"] is None
        assert (
            invalid["evidence"]["plan_evaluated_at"]
            == detail["evidence"]["plan_evaluated_at"]
        )
        # The three unchanged candidates expired while the worker was quiet.
        # Their fresh tick records both departure and reentry. BTC only departs.
        audit_after_gap = len(ready) + 2 * (len(ready) - 1) + 1
        assert await counts(migration) == (12, len(ready), audit_after_gap, 0, 0, 0)
        async with migration.connect() as db:
            events = (
                await db.execute(
                    text("""
                SELECT target, outcome, details->>'reason' AS reason
                FROM audit_events WHERE category='decision'
            """)
                )
            ).all()
        for row in ready:
            outcomes = [
                (event.outcome, event.reason)
                for event in events
                if event.target == f"signal:{row['id']}"
            ]
            if row["id"] == opportunity["id"]:
                assert sorted(outcomes) == [
                    ("invalidated", "price_drift"),
                    ("ready", "ready"),
                ]
            else:
                assert sorted(outcomes) == [
                    ("invalidated", "snapshot_stale"),
                    ("ready", "ready"),
                    ("ready", "ready"),
                ]

        now += timedelta(seconds=2)
        refresh_quotes(worker, now)
        await worker.persist_snapshot(writer)
        recovered = (await client.get(detail_url)).json()
        assert recovered["opportunity"]["state"] == "ready"
        assert recovered["market_snapshot_at"] != stale["market_snapshot_at"]
        assert (
            recovered["evidence"]["plan_evaluated_at"]
            != detail["evidence"]["plan_evaluated_at"]
        )
        assert await counts(migration) == (12, len(ready), audit_after_gap + 1, 0, 0, 0)

    async with market_writer(runtime) as restarted_writer:
        restarted = await fixture_worker(restarted_writer, clock)
        await restarted.persist_snapshot(restarted_writer)
        detail_after_restart = (await client.get(detail_url)).json()
        assert (
            detail_after_restart["risk_publication_id"]
            > recovered["risk_publication_id"]
        )
        for payload in (detail_after_restart, recovered):
            payload.pop("risk_publication_id")
            payload["opportunity"].pop("risk_publication_id")
            payload["opportunity"].pop("risk_proposal_revision")
            payload["risk"].pop("proposal_revision")
        assert detail_after_restart == recovered
        assert await counts(migration) == (12, len(ready), audit_after_gap + 1, 0, 0, 0)

        now = NOW.replace(minute=15)
        expired = (await client.get(detail_url)).json()
        assert expired["opportunity"]["reason"] == "window_expired"
        assert expired["opportunity"]["rank"] is None
        await restarted.persist_snapshot(restarted_writer)
        assert (await client.get(detail_url)).json()["opportunity"][
            "reason"
        ] == "window_expired"
        async with migration.connect() as db:
            prior = (
                await db.execute(
                    text("""
                SELECT signals.state, signals.details, plans.signal_id
                FROM signals JOIN trade_plans plans
                    ON plans.environment=signals.environment
                    AND plans.signal_id=signals.id
                WHERE signals.environment='paper' AND signals.id=:id
            """),
                    {"id": int(opportunity["id"])},
                )
            ).one()
        assert prior.state == "invalidated"
        assert prior.details["decision"]["reason"] == "superseded"
        assert prior.details["decision"]["score"] is None
        assert (
            prior.details["decision"]["plan"]
            == recovered["evidence"]["decision"]["plan"]
        )
        assert (await switch_live(client)).status_code == 200
        assert (await client.get(PATH)).json()["opportunities"] == []
        assert (await client.get(detail_url)).status_code == 404
        refresh_quotes(restarted, now)
        await restarted.persist_snapshot(restarted_writer)
        live = (await client.get(PATH)).json()
        assert live["environment"] == "live"
        assert {row["id"] for row in live["opportunities"]}.isdisjoint(
            row["id"] for row in snapshot["opportunities"]
        )
        assert (await client.get(detail_url)).status_code == 404

    async with migration.begin() as db:
        await db.execute(text("UPDATE sessions SET revoked_at = clock_timestamp()"))
    assert (await client.get(PATH)).status_code == 401
    assert (await login(client)).status_code == 204
    async with migration.begin() as db:
        await db.execute(
            text(
                "UPDATE sessions SET created_at=clock_timestamp()-interval '1 day', "
                "last_activity_at=clock_timestamp()-interval '1 day'"
            )
        )
    assert (await client.get(PATH)).status_code == 401
    assert (await client.get(detail_url)).status_code == 401


async def test_concurrent_mode_change_discards_analysis_but_keeps_market_status(
    scanner_db, client, monkeypatch
):
    runtime, migration = scanner_db
    monkeypatch.setattr(api, "utc_now", lambda: NOW)
    assert (await login(client)).status_code == 204
    async with market_writer(runtime) as writer:
        worker = await fixture_worker(writer, lambda: NOW)
        reached, proceed = asyncio.Event(), asyncio.Event()
        read = worker.opportunities.windows.read

        async def pause(*args):
            reached.set()
            await proceed.wait()
            return await read(*args)

        monkeypatch.setattr(worker.opportunities.windows, "read", pause)
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(worker.persist_snapshot(writer))
            await asyncio.wait_for(reached.wait(), 5)
            try:
                assert (await switch_live(client)).status_code == 200
            finally:
                proceed.set()
        assert await counts(migration) == (0, 0, 0, 0, 0, 0)
        async with runtime.connect() as db:
            assert (
                await db.scalar(text("SELECT connection FROM market_worker_status"))
                == "connected"
            )
        await worker.persist_snapshot(writer)
        actual = (await client.get(PATH)).json()
        assert actual["environment"] == "live"
        assert len(actual["opportunities"]) == 12


async def test_lineup_change_serializes_and_failed_plan_rolls_back_analysis(
    scanner_db, client, monkeypatch
):
    runtime, migration = scanner_db
    monkeypatch.setattr(api, "utc_now", lambda: NOW)
    assert (await login(client)).status_code == 204
    async with market_writer(runtime) as writer:
        worker = await fixture_worker(writer, lambda: NOW)
        save_plans = worker.opportunities.save_plans

        async def fail(db, *args):
            await save_plans(db, *args)
            await db.execute(text("SELECT 1 / 0"))

        with monkeypatch.context() as patch:
            patch.setattr(worker.opportunities, "save_plans", fail)
            await worker.persist_snapshot(writer)
        assert await counts(migration) == (0, 0, 0, 0, 0, 0)
        async with runtime.connect() as db:
            assert (
                await db.execute(
                    text("SELECT connection, updated_at FROM market_worker_status")
                )
            ).one() == ("connected", NOW)
            assert await db.scalar(text("SELECT count(*) FROM market_pair_status")) == 4
            assert (
                await db.scalar(text("SELECT count(*) FROM market_observations")) == 4
            )

        reading, release, changing = asyncio.Event(), asyncio.Event(), asyncio.Event()
        read = worker.opportunities.windows.read

        async def pause(*args):
            reading.set()
            await release.wait()
            return await read(*args)

        async def change_lineup():
            changing.set()
            return await writer.publish(
                NOW.date() + timedelta(days=1), worker.lineup[:-1], {}
            )

        monkeypatch.setattr(worker.opportunities.windows, "read", pause)
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(worker.persist_snapshot(writer))
            await asyncio.wait_for(reading.wait(), 5)
            mutation = tasks.create_task(change_lineup())
            try:
                await asyncio.wait_for(changing.wait(), 5)
                assert not mutation.done()
            finally:
                release.set()
        assert mutation.result()
        assert (await client.get(PATH)).json()["opportunities"] == []
        await worker.persist_snapshot(writer)
        assert (await client.get(PATH)).json()["opportunities"] == []
        assert (await counts(migration))[0] == 12
        worker.lineup_day, worker.lineup = await writer.latest_universe()
        worker.feed = None
        await worker.persist_snapshot(writer)
        await worker.persist_snapshot(writer)
        async with migration.connect() as db:
            assert (
                await db.scalar(
                    text("""
                SELECT count(*) FROM audit_events
                WHERE category='decision' AND details->>'reason'='lineup_removed'
            """)
                )
                == 1
            )


async def test_candle_boundary_discards_late_publication(scanner_db, monkeypatch):
    runtime, migration = scanner_db
    now = NOW.replace(minute=14, second=59)

    def clock():
        return now

    async with market_writer(runtime) as writer:
        worker = await fixture_worker(writer, clock)
        read = worker.opportunities.windows.read

        async def crosses_boundary(*args):
            nonlocal now
            result = await read(*args)
            now = NOW.replace(minute=15)
            return result

        monkeypatch.setattr(worker.opportunities.windows, "read", crosses_boundary)
        await worker.persist_snapshot(writer)
        assert await counts(migration) == (0, 0, 0, 0, 0, 0)


@pytest.mark.parametrize("deadline", [NOW.replace(minute=15), NOW])
async def test_expiry_during_plan_write_rolls_back_analysis(
    scanner_db, monkeypatch, deadline
):
    runtime, migration = scanner_db
    captured = deadline - timedelta(seconds=1)
    now = captured

    def clock():
        return now

    async with market_writer(runtime) as writer:
        worker = await fixture_worker(writer, clock)
        assert worker.feed is not None
        if deadline == NOW:
            for pair in worker.feed.pairs.values():
                pair.book_at = deadline - timedelta(seconds=30)
        save_plans = worker.opportunities.save_plans

        async def crosses_deadline(*args):
            nonlocal now
            await save_plans(*args)
            now = deadline

        monkeypatch.setattr(worker.opportunities, "save_plans", crosses_deadline)
        await worker.persist_snapshot(writer)
        assert now == deadline
        assert await counts(migration) == (0, 0, 0, 0, 0, 0)
        async with runtime.connect() as db:
            assert (
                await db.scalar(text("SELECT updated_at FROM market_worker_status"))
                == captured
            )


async def test_new_public_failure_invalidates_cached_developing(
    scanner_db, client, monkeypatch
):
    runtime, migration = scanner_db
    now = NOW

    def clock():
        return now

    monkeypatch.setattr(api, "utc_now", clock)
    assert (await login(client)).status_code == 204
    async with market_writer(runtime) as writer:
        worker = await fixture_worker(writer, clock)
        await worker.persist_snapshot(writer)
        # Exercise read-time degradation even if this fixture's strategies fire.
        async with migration.begin() as db:
            signal_id = await db.scalar(
                text("""
                UPDATE signals SET state = 'developing',
                    details = jsonb_set(jsonb_set(
                        details, '{decision,state}', '"developing"'),
                        '{decision,reason}', '"trigger_pending"')
                WHERE id = (SELECT min(id) FROM signals)
                RETURNING id
            """)
            )
        url = f"{PATH}/{signal_id}"
        assert (await client.get(url)).json()["opportunity"]["state"] == "developing"
        now += timedelta(seconds=2)
        await writer.save_status("reconnecting", now, [], [])
        detail = (await client.get(url)).json()
        assert detail["opportunity"]["state"] == "invalidated"
        assert detail["opportunity"]["reason"] == "snapshot_stale"
        assert detail["regime"]["state"] == "unavailable"


async def test_phase_five_preserves_grants_rls_and_append_only_audit(scanner_db):
    runtime, migration = scanner_db
    async with market_writer(runtime) as writer:
        worker = await fixture_worker(writer, lambda: NOW)
        await worker.persist_snapshot(writer)
    async with runtime.begin() as db:
        await set_trading_environment(db, Environment.LIVE)
        assert await db.scalar(text("SELECT count(*) FROM signals")) == 0
        assert await db.scalar(text("SELECT count(*) FROM trade_plans")) == 0
        assert set(
            (
                await db.scalars(
                    text(
                        "SELECT scanner_strategy FROM strategy_versions "
                        "WHERE version=1 AND scanner_strategy IS NOT NULL"
                    )
                )
            ).all()
        ) == {"breakout", "mean_reversion", "trend_following"}
    for statement in (
        "UPDATE strategy_versions SET parameters='{}'",
        "DELETE FROM audit_events",
        """
        INSERT INTO signals(environment,instrument_id,strategy_version_id,
                            operation_mode,state)
        SELECT 'live', instrument_id,strategy_version_id,'manual','wrong'
        FROM signals LIMIT 1
        """,
        """
        INSERT INTO trade_plans(environment,signal_id,operation_mode,
                                entry_price,quantity,stop_price)
        SELECT 'live', signal_id,'manual',1,1,1 FROM trade_plans LIMIT 1
        """,
        """
        INSERT INTO audit_events(id,environment,category,action,target,outcome,
                                 correlation_id,details)
        VALUES(gen_random_uuid(),'live','decision','test','test','test',gen_random_uuid(),'{}')
        """,
    ):
        with pytest.raises(DBAPIError, match="permission denied|row-level security"):
            async with runtime.begin() as db:
                await set_trading_environment(db, Environment.PAPER)
                await db.execute(text(statement))
    async with runtime.begin() as db:
        await set_trading_environment(db, Environment.PAPER)
        assert (
            await db.execute(
                text("UPDATE signals SET state='wrong' WHERE environment='live'")
            )
        ).rowcount == 0
    assert (await counts(migration))[:2] == (12, 4)
