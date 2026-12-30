import asyncio
import os
from contextlib import asynccontextmanager
from datetime import timedelta
from decimal import Decimal as D

import pytest
from app.api import paper as api_paper
from app.api import risk as api_risk
from app.models.schema import orders, paper_positions, positions
from app.services import paper_account, paper_store, trading_modes
from app.services.auth import AuthService
from app.services.market_rules import Book, Candle
from app.services.market_store import epoch_ms, market_writer
from app.services.market_worker import MarketWorker
from app.services.paper_execution import Execution, PaperFill, PaperPosition
from app.services.risk_filters import Lot, Notional, Reference
from app.services.trading import Environment, OperationMode, set_trading_environment
from app.services.trading_modes import (
    PAPER_API_LEASE,
    maintain_paper_api_lease,
    paper_api_ready,
    read_mode_state,
)
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from scanner_fixtures import fixture_worker, refresh_quotes
from test_opportunities import NOW, scanner_db, switch_live
from test_phase_two import HEADERS, client, databases, login, seeded
from test_risk_integration import revision, risk_db, set_policy

__all__ = ["client", "databases", "risk_db", "scanner_db", "seeded"]
pytestmark = pytest.mark.skipif(
    not os.getenv("PHASE_TWO_TEST_DATABASE"), reason="Requires disposable PostgreSQL"
)


@pytest.fixture
async def paper_db(risk_db, monkeypatch):
    runtime, migration = risk_db
    monkeypatch.setattr(api_paper, "engine", runtime)
    monkeypatch.setattr(api_paper, "auth", AuthService(runtime))
    yield runtime, migration
    async with migration.begin() as db:
        await db.execute(
            text(
                "TRUNCATE paper_approvals, paper_positions, paper_journal, "
                "paper_wallet, paper_fill_allocations"
            )
        )


async def configure(client):
    assert (await login(client)).status_code == 204
    risk = (await client.get("/api/risk")).json()
    response = await set_policy(
        client,
        risk,
        opening_usdt="1000",
        daily_cap="20",
        weekly_cap="50",
        max_drawdown=".25",
        paper_extensions=False,
    )
    assert response.status_code == 200


def replace_book(
    worker, symbol, at, bid, ask, sequence, *, bid_size="1000", ask_size="1000"
):
    pair = worker.feed.pairs[symbol]
    pair.book = Book.snapshot(
        {
            "lastUpdateId": sequence,
            "bids": [[str(bid), bid_size]],
            "asks": [[str(ask), ask_size], [str(D(ask) + D(".04")), "1000"]],
        }
    )
    pair.book_at = at
    pair.risk_rules = pair.risk_rules.model_copy(
        update={
            "observed_at": at,
            "market_quantity": Lot(
                minimum=D(".0001"), maximum=D("100"), step=D(".0001")
            ),
            "notionals": (Notional(minimum=D("1"), minutes=0, market_minimum=True),),
            "reference": Reference(checked_at=at, last_price=D(bid), last_at=at),
        }
    )
    return pair


def approval_action(paper, approval, approve):
    return {
        "signal_id": approval["signal_id"],
        "expected_revision": approval["revision"],
        "expected_mode_revision": paper["mode_revision"],
        "approve": approve,
    }


async def paper_status(client):
    response = await client.get("/api/paper")
    assert response.status_code == 200, response.text
    return response.json()


async def test_pooled_residuals_use_one_filter_valid_order_and_conserve_ledger(
    paper_db, client, monkeypatch
):
    runtime, migration = paper_db
    monkeypatch.setattr(api_paper, "utc_now", lambda: NOW)
    monkeypatch.setattr(api_risk, "utc_now", lambda: NOW)
    await configure(client)
    async with market_writer(runtime) as writer:
        worker = await fixture_worker(writer, lambda: NOW)
        pair = replace_book(worker, "BTCUSDT", NOW, "100", "100.01", 10)
        pair.risk_rules = pair.risk_rules.model_copy(
            update={
                "notionals": (Notional(minimum=D(5), minutes=0, market_minimum=True),)
            }
        )
        mark_at = NOW - timedelta(seconds=29, milliseconds=800)
        buy = Execution(
            requested=D(".05"),
            fills=(
                PaperFill(quantity=D(".03"), price=D(100), gross=D(3), fee=D(".003")),
            ),
        )
        async with writer.transaction() as db:
            mode = await read_mode_state(db, for_write=True)
            await set_trading_environment(db, Environment.PAPER)
            wallet = await paper_account.fund_wallet(
                db, mode, NOW, D(1000), None, "funding:opening"
            )
            for _ in range(2):
                position_id = await db.scalar(
                    positions.insert()
                    .values(
                        environment=Environment.PAPER,
                        instrument_id=pair.instrument_id,
                        operation_mode=OperationMode.MANUAL,
                        quantity=D(".03"),
                        average_entry_price=D(100),
                        closed_at=NOW,
                    )
                    .returning(positions.c.id)
                )
                state = PaperPosition(
                    opened_at=mark_at,
                    symbol="BTCUSDT",
                    strategy="breakout",
                    setup=D(98),
                    quantity=D(".03"),
                    average_entry=D(100),
                    gross_basis=D(3),
                    basis=D("3.003"),
                    original_stop=D(95),
                    original_target=D(110),
                    stop=D(95),
                    target=D(110),
                    mark=D(100),
                    mark_at=mark_at,
                    dust="exchange_min_notional",
                )
                await db.execute(
                    paper_positions.insert().values(
                        environment=Environment.PAPER,
                        position_id=position_id,
                        active=False,
                        details=state.model_dump(mode="json"),
                    )
                )
                order_id = await db.scalar(
                    orders.insert()
                    .values(
                        environment=Environment.PAPER,
                        instrument_id=pair.instrument_id,
                        position_id=position_id,
                        operation_mode=OperationMode.MANUAL,
                        side="buy",
                        state="canceled",
                        quantity=D(".05"),
                        limit_price=D(100),
                    )
                    .returning(orders.c.id)
                )
                await paper_store.store_fills(db, order_id, buy, mark_at)
                wallet = wallet.buy(buy)
            await paper_account.save_wallet(db, wallet)
        risk = (await client.get("/api/risk")).json()
        assert risk["account"]["expires_at"] == (
            NOW + timedelta(milliseconds=200)
        ).isoformat().replace("+00:00", "Z")
        await worker.persist_snapshot(writer)
        response = await paper_status(client)
        assert response["positions"] == []
        assert response["wallet"]["reconciled"]
        assert D(response["wallet"]["free"]) == D(1000) + D(
            response["wallet"]["net_realized"]
        )
        async with writer.transaction() as db:
            await set_trading_environment(db, Environment.PAPER)
            saved = await paper_account.load_wallet(db)
            assert await paper_account.check_ledger(db, saved[1])
    async with migration.connect() as db:
        assert (
            await db.execute(
                text("SELECT quantity, state FROM orders WHERE side='sell'")
            )
        ).one() == (D(".06"), "filled")
        assert (
            await db.execute(
                text("SELECT quantity FROM paper_fill_allocations ORDER BY position_id")
            )
        ).scalars().all() == [D(".03"), D(".03")]


@pytest.fixture
async def api_lease(paper_db):
    runtime, _ = paper_db
    task = asyncio.create_task(maintain_paper_api_lease(runtime))
    try:
        async with asyncio.timeout(3):
            while True:
                async with runtime.begin() as db:
                    await read_mode_state(db)
                    if await paper_api_ready(db):
                        break
                await asyncio.sleep(0)
        yield task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_paper_manual_partial_buy_funding_stop_and_access(
    paper_db, client, monkeypatch
):
    runtime, migration = paper_db
    now = NOW
    monkeypatch.setattr(api_paper, "utc_now", lambda: now)
    monkeypatch.setattr(api_risk, "utc_now", lambda: now)
    assert (await client.get("/api/paper")).status_code == 401
    await configure(client)
    async with market_writer(runtime) as writer:
        worker = await fixture_worker(writer, lambda: now)
        replace_book(worker, "BTCUSDT", now, "101.134", "101.154", 10, ask_size=".5")
        await worker.persist_snapshot(writer)
        paper = await paper_status(client)
        approved = next(
            item
            for item in paper["approvals"]
            if item["symbol"] == "BTCUSDT" and item["terms"]["quantity"]
        )
        action = approval_action(paper, approved, True)
        assert (
            await client.post(
                "/api/paper/approval",
                json=action,
                headers={"Origin": "https://example.test"},
            )
        ).status_code == 403
        responses = await asyncio.gather(
            *(
                client.post("/api/paper/approval", json=action, headers=HEADERS)
                for _ in range(2)
            )
        )
        assert [response.status_code for response in responses] == [200, 200]
        paper = await paper_status(client)
        position = paper["positions"][0]["position"]
        assert D(position["quantity"]) == D(".5")
        assert D(position["stop"]) < D(position["average_entry"])
        assert D(paper["wallet"]["reserved"]) == 0
        marked_holdings = D(position["quantity"]) * D(position["mark"])
        estimated_total = D(paper["wallet"]["free"]) + marked_holdings
        assert D(paper["wallet"]["holdings_value_usdt"]) == marked_holdings
        assert D(paper["wallet"]["estimated_total_usdt"]) == estimated_total
        assert paper["wallet"]["estimated_total_php"] is None
        net_pnl = D(paper["positions"][0]["net_unrealized"])
        assert net_pnl < 0
        assert D(paper["wallet"]["estimated_net_pnl_usdt"]) == net_pnl
        assert paper["wallet"]["estimated_net_pnl_php"] is None
        trade = next(
            item for item in paper["journal"] if item["kind"] == "paper_buy_approved"
        )
        assert trade["details"]["state"] == "canceled"
        assert (await switch_live(client)).status_code == 409
        risk = (await client.get("/api/risk")).json()
        updated = await set_policy(
            client,
            risk,
            **(
                risk["policy"]
                | {
                    "fx": {
                        "php_per_usdt": "58",
                        "source": "Test FX",
                        "observed_at": now.isoformat(),
                    }
                }
            ),
        )
        assert updated.status_code == 200, updated.text
        valued = await paper_status(client)
        assert D(valued["wallet"]["estimated_total_php"]) == (
            estimated_total * D(58)
        ).quantize(D(".01"))
        assert D(valued["wallet"]["estimated_net_pnl_php"]) == (
            net_pnl * D(58)
        ).quantize(D(".01"))
        funded = await client.post(
            "/api/risk/confirm-paper-funding",
            headers=HEADERS,
            json={**revision(updated.json()), "confirmed_usdt": "1100"},
        )
        assert funded.status_code == 200
        assert (
            D(funded.json()["account"]["free_usdt"]) == D(paper["wallet"]["free"]) + 100
        )
        assert D(funded.json()["realized_net_usdt"]) == 0
        assert (
            D((await paper_status(client))["wallet"]["estimated_net_pnl_usdt"])
            == net_pnl
        )

        now += timedelta(seconds=31)
        stale = await paper_status(client)
        assert stale["wallet"]["estimated_total_usdt"] is None
        assert stale["wallet"]["estimated_total_php"] is None
        assert stale["wallet"]["estimated_net_pnl_usdt"] is None
        assert stale["wallet"]["estimated_net_pnl_php"] is None
        replace_book(worker, "BTCUSDT", now, "98", "98.01", 11, bid_size=".4")
        await worker.persist_snapshot(writer)
        partial = await paper_status(client)
        assert D(partial["positions"][0]["position"]["quantity"]) == D(".1")
        assert D(partial["wallet"]["holdings_value_usdt"]) == D("9.8")
        assert D(partial["wallet"]["estimated_total_usdt"]) == D(
            partial["wallet"]["free"]
        ) + D("9.8")
        assert D(partial["wallet"]["estimated_net_pnl_usdt"]) == D(
            partial["wallet"]["net_realized"]
        ) + D(partial["positions"][0]["net_unrealized"])
        await worker.persist_snapshot(writer)
        assert D(
            (await paper_status(client))["positions"][0]["position"]["quantity"]
        ) == D(".1")

        now += timedelta(seconds=2)
        replace_book(worker, "BTCUSDT", now, "98.02", "98.03", 12, bid_size=".0999")
        await worker.persist_snapshot(writer)
        paper = await paper_status(client)
        residual = paper["positions"][0]["position"]
        assert residual["dust"] and D(residual["quantity"]) == D(".0001")
        assert D(paper["wallet"]["free"]) + D(residual["basis"]) == D(1100) + D(
            paper["wallet"]["net_realized"]
        )
        account = (await client.get("/api/risk")).json()
        assert D(account["paper_exposure"]["BTCUSDT"]) == D(".0001")
        assert D(paper["wallet"]["net_realized"]) < D(0)
        assert (await switch_live(client)).status_code == 200
        worker.lineup = [pair for pair in worker.lineup if pair.symbol != "BTCUSDT"]
        assert ("BTCUSDT", "BTC") in await worker.paper_instruments(writer)
        live = await paper_status(client)
        assert (
            live["wallet"] is None and live["journal"] == [] and live["approvals"] == []
        )
        assert (
            await client.post("/api/paper/approval", json=action, headers=HEADERS)
        ).status_code == 409
    async with runtime.begin() as db:
        assert await db.scalar(text("SELECT count(*) FROM paper_journal")) == 0
        await set_trading_environment(db, Environment.LIVE)
        assert await db.scalar(text("SELECT count(*) FROM paper_journal")) == 0
        await set_trading_environment(db, Environment.PAPER)
        with pytest.raises(DBAPIError):
            async with db.begin_nested():
                await db.execute(text("DELETE FROM paper_journal"))
    async with migration.connect() as db:
        assert (
            await db.scalar(
                text(
                    "SELECT count(*) FROM orders WHERE side='buy' "
                    "AND environment='paper'"
                )
            )
            == 1
        )
        assert (
            await db.scalar(
                text(
                    "SELECT count(*) FROM orders WHERE side='sell' "
                    "AND environment='paper'"
                )
            )
            == 2
        )
        assert (
            await db.scalar(
                text("SELECT count(*) FROM orders WHERE environment='live'")
            )
            == 0
        )


async def test_paper_automation_and_protection_after_manual_reset(
    paper_db, client, monkeypatch, api_lease
):
    runtime, migration = paper_db
    now = NOW
    monkeypatch.setattr(api_paper, "utc_now", lambda: now)
    monkeypatch.setattr(api_risk, "utc_now", lambda: now)
    await configure(client)
    async with market_writer(runtime) as writer:
        worker = await fixture_worker(writer, lambda: now)
        await worker.persist_snapshot(writer)
        assert (await paper_status(client))["positions"] == []
        mode = (await client.get("/api/trading-mode")).json()
        activated = await client.post(
            "/api/trading-mode",
            headers=HEADERS,
            json={
                "environment": "paper",
                "operation_mode": "automated",
                "expected_revision": mode["revision"],
                "confirmed": True,
            },
        )
        assert activated.status_code == 200
        for symbol, pair in worker.feed.pairs.items():
            close = pair.ticker_price
            replace_book(worker, symbol, now, close - D(".01"), close + D(".01"), 10)
        await worker.persist_snapshot(writer)
        paper = await paper_status(client)
        assert len(paper["positions"]) == 1
        position = paper["positions"][0]["position"]
        assert paper["journal"][0]["kind"] == "paper_buy_automated"
        replacement = MarketWorker(worker.client, worker.settings, clock=lambda: now)
        started = asyncio.Event()

        async def wait_for_signal(storage):
            started.set()
            await asyncio.Event().wait()

        for operation in ("ingest", "refresh", "persist_status"):
            monkeypatch.setattr(replacement, operation, wait_for_signal)
        replacing = asyncio.create_task(replacement.run_writer(writer))
        try:
            async with asyncio.timeout(3):
                await started.wait()
        finally:
            replacing.cancel()
            await asyncio.gather(replacing, return_exceptions=True)
        assert (await client.get("/api/trading-mode")).json()[
            "operation_mode"
        ] == "manual"
        assert (await paper_status(client))["positions"][0]["position"][
            "stop"
        ] == position["stop"]

        now += timedelta(seconds=2)
        refresh_quotes(worker, now)
        target = D(position["target"]) + D(".01")
        replace_book(
            worker, position["symbol"], now, str(target), str(target + D(".01")), 15
        )
        await worker.persist_snapshot(writer)
        assert (await paper_status(client))["positions"] == []
        assert (await paper_status(client))["journal"][0]["kind"] == "paper_take_profit"
        await worker.persist_snapshot(writer)
    async with migration.connect() as db:
        assert (
            await db.scalar(
                text(
                    "SELECT count(*) FROM orders WHERE side='buy' "
                    "AND environment='paper'"
                )
            )
            == 1
        )


async def test_rejected_and_stale_approval_cannot_create_an_order(
    paper_db, client, monkeypatch
):
    runtime, migration = paper_db
    now = NOW
    monkeypatch.setattr(api_paper, "utc_now", lambda: now)
    monkeypatch.setattr(api_risk, "utc_now", lambda: now)
    await configure(client)
    async with market_writer(runtime) as writer:
        worker = await fixture_worker(writer, lambda: now)
        await worker.persist_snapshot(writer)
        paper = await paper_status(client)
        first, second = paper["approvals"][:2]
        assert (
            await client.post(
                "/api/paper/approval",
                headers=HEADERS,
                json=approval_action(paper, first, False),
            )
        ).status_code == 200
        assert (
            await client.post(
                "/api/paper/approval",
                headers=HEADERS,
                json=approval_action(paper, first, True),
            )
        ).status_code == 409
        now += timedelta(seconds=31)
        assert (
            await client.post(
                "/api/paper/approval",
                headers=HEADERS,
                json=approval_action(paper, second, True),
            )
        ).status_code == 409
    async with migration.connect() as db:
        assert await db.scalar(text("SELECT count(*) FROM orders")) == 0


async def test_worker_lease_loss_invalidates_an_otherwise_fresh_approval(
    paper_db, client, monkeypatch
):
    runtime, migration = paper_db
    monkeypatch.setattr(api_paper, "utc_now", lambda: NOW)
    await configure(client)
    async with market_writer(runtime) as writer:
        worker = await fixture_worker(writer, lambda: NOW)
        await worker.persist_snapshot(writer)
        paper = await paper_status(client)
        approval = next(row for row in paper["approvals"] if row["terms"]["quantity"])
    async with migration.connect() as db:
        assert (
            await db.scalar(text("SELECT connection FROM market_worker_status"))
            == "connected"
        )
    assert (await paper_status(client))["approvals"] == []
    denied = await client.post(
        "/api/paper/approval",
        headers=HEADERS,
        json=approval_action(paper, approval, True),
    )
    assert denied.status_code == 409
    async with market_writer(runtime) as replacement:
        assert replacement.tenure != writer.tenure
        assert (await paper_status(client))["approvals"] == []
        stale = await client.post(
            "/api/paper/approval",
            headers=HEADERS,
            json=approval_action(paper, approval, True),
        )
        assert stale.status_code == 409
    async with migration.connect() as db:
        assert await db.scalar(text("SELECT count(*) FROM orders")) == 0


async def test_detached_feed_during_publication_cannot_authorize_automatic_buy(
    paper_db, client, monkeypatch, api_lease
):
    runtime, migration = paper_db
    await configure(client)
    mode = (await client.get("/api/trading-mode")).json()
    assert (
        await client.post(
            "/api/trading-mode",
            headers=HEADERS,
            json={
                "environment": "paper",
                "operation_mode": "automated",
                "expected_revision": mode["revision"],
                "confirmed": True,
            },
        )
    ).status_code == 200
    async with market_writer(runtime) as writer:
        worker = await fixture_worker(writer, lambda: NOW)
        feed = worker.feed
        original = worker.opportunities.publish

        async def disconnect(*args, **kwargs):
            await original(*args, **kwargs)
            feed.connected = False

        monkeypatch.setattr(worker.opportunities, "publish", disconnect)
        await worker.persist_snapshot(writer)
        async with migration.connect() as db:
            assert await db.scalar(text("SELECT count(*) FROM orders")) == 0
            assert (
                await db.scalar(text("SELECT connection FROM market_worker_status"))
                == "reconnecting"
            )
        feed.connected = True
        monkeypatch.setattr(worker.opportunities, "publish", original)
        await worker.persist_snapshot(writer)
        async with migration.connect() as db:
            assert (
                await db.scalar(text("SELECT count(*) FROM orders WHERE side='buy'"))
                == 1
            )


async def test_manual_approval_cannot_use_a_snapshot_detached_during_commit(
    paper_db, client, monkeypatch
):
    runtime, migration = paper_db
    monkeypatch.setattr(api_paper, "utc_now", lambda: NOW)
    await configure(client)
    async with market_writer(runtime) as writer:
        worker = await fixture_worker(writer, lambda: NOW)
        await worker.persist_snapshot(writer)
        paper = await paper_status(client)
        approval = next(row for row in paper["approvals"] if row["terms"]["quantity"])
        payload = approval_action(paper, approval, True)
        original = writer._transaction
        raced = False

        @asynccontextmanager
        async def detach_at_publication_commit(*, repeatable_read=False):
            nonlocal raced
            async with original(repeatable_read=repeatable_read) as db:
                yield db
            if repeatable_read:
                raced = True
                worker.feed.connected = False
                async with migration.connect() as db:
                    assert (
                        await db.scalar(
                            text("SELECT connection FROM market_worker_status")
                        )
                        == "connected"
                    )
                denied = await client.post(
                    "/api/paper/approval", headers=HEADERS, json=payload
                )
                assert denied.status_code == 409
                assert denied.json()["detail"]["code"] == "paper_approval_refreshing"

        monkeypatch.setattr(writer, "_transaction", detach_at_publication_commit)
        await worker.persist_snapshot(writer)
        assert raced
        async with migration.connect() as db:
            assert await db.scalar(text("SELECT count(*) FROM orders")) == 0
            assert (
                await db.scalar(text("SELECT connection FROM market_worker_status"))
                == "reconnecting"
            )
        monkeypatch.setattr(writer, "_transaction", original)
        worker.feed.connected = True
        await worker.persist_snapshot(writer)
        recovered = await client.post(
            "/api/paper/approval", headers=HEADERS, json=payload
        )
        assert recovered.status_code == 200


@pytest.mark.parametrize(
    "change", ["detach", "expire_before_exit", "expire_before_order"]
)
async def test_protection_revalidates_market_after_database_reads(
    paper_db, client, monkeypatch, change
):
    runtime, migration = paper_db
    now = NOW
    monkeypatch.setattr(api_paper, "utc_now", lambda: now)
    await configure(client)
    async with market_writer(runtime) as writer:
        worker = await fixture_worker(writer, lambda: now)
        replace_book(worker, "BTCUSDT", now, "101.134", "101.154", 10, ask_size=".5")
        await worker.persist_snapshot(writer)
        paper = await paper_status(client)
        approval = next(
            row
            for row in paper["approvals"]
            if row["symbol"] == "BTCUSDT" and row["terms"]["quantity"]
        )
        assert (
            await client.post(
                "/api/paper/approval",
                headers=HEADERS,
                json=approval_action(paper, approval, True),
            )
        ).status_code == 200
        original = (await paper_status(client))["positions"][0]["position"]
        stop, target = D(original["stop"]), D(original["target"])
        candle_check = paper_store.check_exit_candles
        ledger_check = paper_store.check_ledger
        checked = False

        async def change_in_candle_read(*args):
            nonlocal checked, now
            result = await candle_check(*args)
            checked = True
            if change == "detach":
                worker.feed.connected = False
            else:
                now += timedelta(seconds=31)
            return result

        async def expire_in_ledger_read(*args):
            nonlocal checked, now
            result = await ledger_check(*args)
            checked = True
            now += timedelta(seconds=31)
            return result

        now += timedelta(seconds=2)
        bid = {
            "detach": target - D(".02"),
            "expire_before_exit": target + D(".02"),
            "expire_before_order": stop - D(".02"),
        }[change]
        replace_book(worker, "BTCUSDT", now, bid, bid + D(".01"), 11)
        if change == "expire_before_order":
            monkeypatch.setattr(paper_store, "check_ledger", expire_in_ledger_read)
        else:
            monkeypatch.setattr(
                paper_store, "check_exit_candles", change_in_candle_read
            )
        await worker.persist_snapshot(writer)
        assert checked
        paper = await paper_status(client)
        position = paper["positions"][0]["position"]
        assert position["stop"] == original["stop"]
        assert position["target"] == original["target"]
        assert all(
            event["kind"] != "paper_stop_tightened" for event in paper["journal"]
        )
        async with migration.connect() as db:
            assert await db.scalar(text("SELECT count(*) FROM orders")) == 1
            if change == "detach":
                assert (
                    await db.scalar(text("SELECT connection FROM market_worker_status"))
                    == "reconnecting"
                )
        if change != "detach":
            assert position["exit_pending"] == (
                "paper_take_profit"
                if change == "expire_before_exit"
                else "paper_stop_loss"
            )
            monkeypatch.setattr(paper_store, "check_exit_candles", candle_check)
            monkeypatch.setattr(paper_store, "check_ledger", ledger_check)
            bid = stop + D(".02")
            replace_book(worker, "BTCUSDT", now, bid, bid + D(".01"), 12)
            await worker.persist_snapshot(writer)
            assert (await paper_status(client))["positions"] == []


async def test_submission_rechecks_expiry_after_loading_its_final_evidence(
    paper_db, client, monkeypatch
):
    runtime, migration = paper_db
    now = NOW
    monkeypatch.setattr(api_paper, "utc_now", lambda: now)
    await configure(client)
    async with market_writer(runtime) as writer:
        worker = await fixture_worker(writer, lambda: now)
        await worker.persist_snapshot(writer)
        paper = await paper_status(client)
        approval = next(row for row in paper["approvals"] if row["terms"]["quantity"])
        original = paper_store.lease_tenures

        async def delayed(db, keys):
            nonlocal now
            result = await original(db, keys)
            now += timedelta(seconds=20)
            return result

        monkeypatch.setattr(paper_store, "lease_tenures", delayed)
        response = await client.post(
            "/api/paper/approval",
            headers=HEADERS,
            json=approval_action(paper, approval, True),
        )
        assert response.status_code == 409
    async with migration.connect() as db:
        assert await db.scalar(text("SELECT count(*) FROM orders")) == 0
        assert await db.scalar(text("SELECT count(*) FROM paper_wallet")) == 0


@pytest.mark.parametrize("replace_api", [False, True])
async def test_automated_order_rechecks_api_lease_after_risk_assessment(
    paper_db, client, monkeypatch, api_lease, replace_api
):
    runtime, migration = paper_db
    await configure(client)
    mode = (await client.get("/api/trading-mode")).json()
    assert (
        await client.post(
            "/api/trading-mode",
            headers=HEADERS,
            json={
                "environment": "paper",
                "operation_mode": "automated",
                "expected_revision": mode["revision"],
                "confirmed": True,
            },
        )
    ).status_code == 200
    original = paper_store.lease_tenures
    checked = False

    async with runtime.connect() as replacement:

        async def lose_api(db, keys):
            nonlocal checked
            if not checked:
                checked = True
                api_lease.cancel()
                await asyncio.gather(api_lease, return_exceptions=True)
                if replace_api:
                    assert await replacement.scalar(
                        text("SELECT pg_try_advisory_lock(:key)"),
                        {"key": PAPER_API_LEASE},
                    )
            return await original(db, keys)

        monkeypatch.setattr(paper_store, "lease_tenures", lose_api)
        try:
            async with market_writer(runtime) as writer:
                worker = await fixture_worker(writer, lambda: NOW)
                await worker.persist_snapshot(writer)
        finally:
            if replace_api:
                await replacement.invalidate()
    assert checked
    async with migration.connect() as db:
        assert await db.scalar(text("SELECT count(*) FROM orders")) == 0


async def test_write_failure_rolls_back_and_racing_mode_cannot_bypass_the_open_position(
    paper_db, client, monkeypatch
):
    runtime, migration = paper_db
    monkeypatch.setattr(api_paper, "utc_now", lambda: NOW)
    await configure(client)
    async with market_writer(runtime) as writer:
        worker = await fixture_worker(writer, lambda: NOW)
        await worker.persist_snapshot(writer)
        paper = await paper_status(client)
        approved = next(row for row in paper["approvals"] if row["terms"]["quantity"])
        action = approval_action(paper, approved, True)
        original_audit = paper_account.append_audit

        async def broken_audit(db, action, *args, **kwargs):
            if action == "paper_buy_approved":
                raise SQLAlchemyError("injected Paper audit write failure")
            return await original_audit(db, action, *args, **kwargs)

        monkeypatch.setattr(paper_account, "append_audit", broken_audit)
        fail = await client.post("/api/paper/approval", headers=HEADERS, json=action)
        assert fail.status_code == 503
        async with migration.connect() as db:
            for table in (
                "orders",
                "fills",
                "positions",
                "paper_wallet",
                "paper_journal",
            ):
                assert await db.scalar(text(f"SELECT count(*) FROM {table}")) == 0

        monkeypatch.setattr(paper_account, "append_audit", original_audit)
        original_execute = paper_store.execute_buy
        entered = asyncio.Event()
        release = asyncio.Event()

        async def pause_while_holding_mode(*args, **kwargs):
            entered.set()
            await release.wait()
            return await original_execute(*args, **kwargs)

        monkeypatch.setattr(paper_store, "execute_buy", pause_while_holding_mode)
        submission = asyncio.create_task(
            client.post("/api/paper/approval", headers=HEADERS, json=action)
        )
        async with asyncio.timeout(5):
            await entered.wait()
            switch = asyncio.create_task(switch_live(client))
            await asyncio.sleep(0)
            release.set()
            approved, denied = await asyncio.gather(submission, switch)
        assert approved.status_code == 200 and denied.status_code == 409
    async with migration.connect() as db:
        assert await db.scalar(text("SELECT count(*) FROM orders")) == 1


async def test_earliest_repaired_close_latches_exit_and_mismatched_ledger_blocks_sell(
    paper_db, client, monkeypatch
):
    runtime, migration = paper_db
    now = NOW
    monkeypatch.setattr(api_paper, "utc_now", lambda: now)
    monkeypatch.setattr(api_risk, "utc_now", lambda: now)
    await configure(client)
    async with market_writer(runtime) as writer:
        worker = await fixture_worker(writer, lambda: now)
        replace_book(worker, "BTCUSDT", now, "101.134", "101.154", 10, ask_size=".5")
        await worker.persist_snapshot(writer)
        paper = await paper_status(client)
        approval = next(
            row
            for row in paper["approvals"]
            if row["symbol"] == "BTCUSDT" and row["terms"]["quantity"]
        )
        response = await client.post(
            "/api/paper/approval",
            headers=HEADERS,
            json=approval_action(paper, approval, True),
        )
        assert response.status_code == 200
        now += timedelta(seconds=1)
        pair = replace_book(worker, "BTCUSDT", now, "101.13", "101.15", 11)
        pair.book = Book.snapshot(
            {
                "lastUpdateId": 11,
                "bids": [["101.13", ".5"]],
                "asks": [["101.15", ".5"]],
            },
            depth_limit=1,
        )
        assert pair.book.measure(worker.settings).reason == "book_depth_incomplete"
        await worker.persist_snapshot(writer)
        still_open = await paper_status(client)
        assert D(still_open["positions"][0]["position"]["quantity"]) == D(".5")

        now += timedelta(minutes=30)
        pair = replace_book(worker, "BTCUSDT", now, "101.13", "101.15", 12)
        opened = NOW.replace(minute=0, second=0)
        for offset, close in ((0, D(99)), (15, D(102))):
            point = epoch_ms(opened + timedelta(minutes=offset))
            await writer.save_candles(
                pair.instrument_id,
                "15m",
                [Candle(point, close, close, close, close, D(1), close)],
            )
        async with migration.begin() as db:
            await db.execute(
                text("UPDATE positions SET quantity=0.1 WHERE environment='paper'")
            )
        await worker.persist_snapshot(writer)
        blocked = await paper_status(client)
        assert blocked["journal"][0]["kind"] == "paper_reconciliation_required"
        assert not blocked["wallet"]["reconciled"]
        async with migration.begin() as db:
            await db.execute(
                text("UPDATE positions SET quantity=0.5 WHERE environment='paper'")
            )
        await worker.persist_snapshot(writer)
        exited = await paper_status(client)
        assert exited["positions"] == []
        assert exited["journal"][0]["kind"] == "paper_defensive_exit"


async def test_failed_api_startup_keeps_previous_automation_disabled_during_reset_retry(
    paper_db, client, monkeypatch
):
    runtime, migration = paper_db
    monkeypatch.setattr(api_paper, "utc_now", lambda: NOW)
    await configure(client)
    async with migration.begin() as db:
        await db.execute(text("UPDATE app_settings SET operation_mode='automated'"))
    original = trading_modes.reset_operation_mode
    reset_failed = asyncio.Event()

    async def fail_first_reset(db):
        if not reset_failed.is_set():
            reset_failed.set()
            raise SQLAlchemyError("injected startup lock failure")
        await original(db)

    monkeypatch.setattr(trading_modes, "reset_operation_mode", fail_first_reset)
    async with market_writer(runtime) as writer:
        worker = await fixture_worker(writer, lambda: NOW)
        lease = asyncio.create_task(maintain_paper_api_lease(runtime))
        try:
            async with asyncio.timeout(4):
                await reset_failed.wait()
                await worker.persist_snapshot(writer)
                async with migration.connect() as db:
                    assert await db.scalar(text("SELECT count(*) FROM orders")) == 0
                while True:
                    async with runtime.begin() as db:
                        mode = await read_mode_state(db)
                        if await paper_api_ready(db):
                            assert mode.operation_mode == OperationMode.MANUAL
                            break
                    await asyncio.sleep(0)
        finally:
            lease.cancel()
            await asyncio.gather(lease, return_exceptions=True)
