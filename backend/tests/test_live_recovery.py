import asyncio
import os
from datetime import timedelta
from decimal import Decimal as D
from uuid import UUID, uuid4

import pytest
from app.models.schema import live_account, live_orders, live_trades, market_instruments
from app.services import live_recovery
from app.services.binance_spot import SpotFill, SpotOrder
from app.services.live_account import LiveSnapshot, binding, set_live_scope
from app.services.live_ledger import ExchangeEvidence, FillValue
from app.services.live_store import (
    PositionState,
    apply_order_readback,
    recorded_orders,
    save_account_observation,
    save_trade,
    store_intent,
)
from app.services.live_worker import project_position
from app.services.market_store import epoch_ms
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert

from test_live_integration import live_db
from test_opportunities import scanner_db, switch_live
from test_paper_execution import sizing
from test_phase_two import HEADERS, audit_rows, client, databases, login, seeded
from test_risk_integration import risk_db, set_policy

__all__ = ["client", "databases", "live_db", "risk_db", "scanner_db", "seeded"]
pytestmark = pytest.mark.skipif(
    not os.getenv("PHASE_TWO_TEST_DATABASE"), reason="Requires disposable PostgreSQL"
)


@pytest.fixture
async def recovery_db(live_db, monkeypatch):
    runtime, migration, spot = live_db
    monkeypatch.setattr(live_recovery, "utc_now", lambda: spot.now)
    original_order = spot.order

    async def order(symbol, client_id=None, exchange_id=None):
        if client_id is None:
            client_id = next(
                (
                    key
                    for key, value in spot.orders.items()
                    if value.exchange_id == exchange_id
                ),
                None,
            )
        return await original_order(symbol, client_id, exchange_id)

    async def fills_since(symbol, trade_id):
        return tuple(
            fill
            for fills in spot.trades.values()
            for fill in fills
            if fill.symbol == symbol and fill.exchange_id >= trade_id
        )

    monkeypatch.setattr(spot, "order", order)
    monkeypatch.setattr(spot, "fills_since", fills_since, raising=False)
    return runtime, migration, spot


async def observe(runtime, spot):
    account = await spot.account()
    orders = await spot.open_orders()
    async with runtime.begin() as db:
        return await save_account_observation(
            db, spot.target, account, orders, spot.now
        )


async def request_scope(client):
    mode = (await client.get("/api/trading-mode")).json()
    return {"target": mode["exchange_target"], "mode_revision": mode["revision"]}


async def test_owner_confirms_exact_funding_from_paper_and_preserves_history(
    recovery_db, client
):
    runtime, migration, spot = recovery_db
    endpoint = "/api/live/funding"
    assert (await client.post(endpoint, headers=HEADERS, json={})).status_code == 401
    assert (await login(client)).status_code == 204
    await observe(runtime, spot)
    async with migration.begin() as db:
        row = (await db.execute(select(live_account))).one()
        snapshot = LiveSnapshot.model_validate(row.snapshot).model_copy(
            update={
                "realized_gains": D(12),
                "realized_losses": D(18),
                "expected_assets": {"BTC": D(0)},
            }
        )
        await db.execute(
            live_account.update().values(
                high_water_usdt=D(1050), snapshot=snapshot.model_dump(mode="json")
            )
        )
    spot.cash += D("250.125")
    await observe(runtime, spot)
    assert (await switch_live(client)).status_code == 409
    shown = (await client.get("/api/live")).json()
    assert D(shown["funding_increase_usdt"]) == D("250.125") and shown["trades"] == []

    body = {**await request_scope(client), "amount_usdt": "250.125", "confirmed": True}
    assert (await client.post(endpoint, json=body)).status_code == 403
    for change, reason in (
        ({"confirmed": False}, "live_funding_confirmation_required"),
        ({"amount_usdt": "250.12"}, "live_funding_mismatch"),
        ({"target": "production"}, "live_recovery_changed"),
    ):
        rejected = await client.post(endpoint, headers=HEADERS, json={**body, **change})
        assert (
            rejected.status_code == 409 and rejected.json()["detail"]["code"] == reason
        )
    spot.free = D("0.01")
    mismatched_asset = await client.post(endpoint, headers=HEADERS, json=body)
    assert mismatched_asset.status_code == 409
    spot.free = D(0)
    assert (await client.post(endpoint, headers=HEADERS, json=body)).status_code == 204
    assert (await client.post(endpoint, headers=HEADERS, json=body)).status_code == 409
    await observe(runtime, spot)
    assert (await switch_live(client)).status_code == 200
    risk = await client.get("/api/risk")
    assert risk.status_code == 200
    account = risk.json()["account"]
    assert D(account["net_deposits"]) == D("1250.125")
    assert D(account["equity"]) == D("1250.125")
    assert D(account["adjusted_equity"]) == D(1000)
    assert D(account["high_water_equity"]) == D(1050)

    async with migration.connect() as db:
        row = (await db.execute(select(live_account))).one()
    snapshot = LiveSnapshot.model_validate(row.snapshot)
    assert row.starting_usdt == D(1000) and snapshot.funding_usdt == D("250.125")
    assert (
        row.starting_usdt + snapshot.funding_usdt
        == snapshot.expected_usdt
        == D("1250.125")
    )
    assert row.high_water_usdt == D(1050)
    assert (snapshot.realized_gains, snapshot.realized_losses) == (D(12), D(18))
    events = [
        row for row in await audit_rows(migration) if row.action == "live_owner_funding"
    ]
    accepted = [row for row in events if row.outcome == "success"]
    assert len(accepted) == 1 and accepted[0].actor_id is not None
    assert D(accepted[0].details["increase_usdt"]) == D("250.125")


async def test_first_confirmed_funding_establishes_an_empty_accounts_baseline(
    recovery_db, client
):
    runtime, _, spot = recovery_db
    assert (await login(client)).status_code == 204
    spot.cash = D(0)
    await observe(runtime, spot)
    assert (await switch_live(client)).status_code == 200
    risk = (await client.get("/api/risk")).json()
    assert not risk["account"]["reconciled"]
    policy = await set_policy(
        client,
        risk,
        allocation_usdt="100",
        daily_cap="20",
        weekly_cap="50",
        max_drawdown=".10",
    )
    assert policy.status_code == 200, policy.text
    assert not policy.json()["protection"]["drawdown"]
    scope = await request_scope(client)
    for total, increase in ((100, "100"), (140, "40")):
        spot.cash = D(total)
        await observe(runtime, spot)
        response = await client.post(
            "/api/live/funding",
            headers=HEADERS,
            json={**scope, "amount_usdt": increase, "confirmed": True},
        )
        assert response.status_code == 204, response.text
    await observe(runtime, spot)
    funded = (await client.get("/api/risk")).json()
    account = funded["account"]
    assert account["reconciled"] and not funded["protection"]["drawdown"]
    assert D(account["net_deposits"]) == D(140)
    assert D(account["adjusted_equity"]) == D(100)
    assert D(account["high_water_equity"]) == D(100)


async def test_funding_rechecks_session_after_signed_reads(
    recovery_db, client, monkeypatch
):
    runtime, migration, spot = recovery_db
    assert (await login(client)).status_code == 204
    await observe(runtime, spot)
    spot.cash += D(100)
    ready, released = asyncio.Event(), asyncio.Event()
    original = spot.account

    async def delayed_account():
        evidence = await original()
        ready.set()
        await released.wait()
        return evidence

    monkeypatch.setattr(spot, "account", delayed_account)
    body = {**await request_scope(client), "amount_usdt": "100", "confirmed": True}
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        response = tasks.create_task(
            client.post("/api/live/funding", headers=HEADERS, json=body)
        )
        await ready.wait()
        async with migration.begin() as db:
            await db.execute(text("DELETE FROM sessions"))
        released.set()
    assert response.result().status_code == 401
    async with migration.connect() as db:
        assert await db.scalar(select(live_account.c.starting_usdt)) == D(1000)
        snapshot = LiveSnapshot.model_validate(
            await db.scalar(select(live_account.c.snapshot))
        )
    assert snapshot.funding_usdt == 0


async def seed_position(
    runtime, migration, spot, *, candidate="recovery-fixture", starting_free=D("0.2")
):
    trade_id = uuid4()
    spot.free = starting_free
    await observe(runtime, spot)
    async with migration.begin() as db:
        instrument = insert(market_instruments).values(
            symbol="BTCUSDT", base_asset="BTC", quote_asset="USDT"
        )
        await db.execute(
            instrument.on_conflict_do_nothing(
                index_elements=[market_instruments.c.symbol]
            )
        )
        instrument_id = await db.scalar(
            select(market_instruments.c.id).where(
                market_instruments.c.symbol == "BTCUSDT"
            )
        )
    async with runtime.begin() as db:
        row = await binding(db)
        await set_live_scope(db, row.target, row.account)
        state = PositionState(
            status="entering",
            asset="BTC",
            sizing=sizing(),
            setup=D(99),
            strategy="breakout",
        )
        await db.execute(
            live_trades.insert().values(
                target=row.target,
                account=row.account,
                id=trade_id,
                candidate=candidate,
                signal_id=17,
                approval_revision=uuid4(),
                instrument_id=instrument_id,
                symbol="BTCUSDT",
                active=True,
                state=state.model_dump(mode="json"),
            )
        )
        baseline = LiveSnapshot.model_validate(row.snapshot).model_copy(
            update={"expected_assets": {"BTC": spot.free}}
        )
        await db.execute(
            live_account.update().values(snapshot=baseline.model_dump(mode="json"))
        )
        row = await binding(db)
        buy = await store_intent(db, row, trade_id, "BTCUSDT", "entry", D(1), D(100))
        spot.drop_entry_response = False
        await spot.submit("BTCUSDT", buy.client_id, "BUY", "LIMIT", D(2), limit=D(100))
        spot.orders[buy.client_id] = spot.orders[buy.client_id].model_copy(
            update={"quantity": D(1), "status": "FILLED"}
        )
        record = (await recorded_orders(db, trade_id))[0]
        trade = (
            await db.execute(select(live_trades).where(live_trades.c.id == trade_id))
        ).one()
        order = spot.orders[buy.client_id]
        fills = tuple(
            FillValue(fill=fill, fee_value=D(0))
            for fill in spot.trades[order.exchange_id]
        )
        await apply_order_readback(
            db, row, trade, record, ExchangeEvidence(order=order, fills=fills)
        )
        await save_trade(
            db, trade_id, project_position(trade, await recorded_orders(db, trade_id))
        )
        stop = await store_intent(db, row, trade_id, "BTCUSDT", "stop", D(1), D(95))
        await spot.submit(
            "BTCUSDT", stop.client_id, "SELL", "STOP_LOSS", D(1), stop=D(95)
        )
        stop_order = spot.orders[stop.client_id]
        record = next(
            order
            for order in await recorded_orders(db, trade_id)
            if order.client_id == stop.client_id
        )
        await apply_order_readback(
            db,
            await binding(db),
            trade,
            record,
            ExchangeEvidence(order=stop_order, fills=()),
        )
    return trade_id, stop.client_id


async def settle_fixture_position(runtime, spot, trade_id, stop_id, quantity):
    spot.settle_cancel(stop_id)
    spot.now += timedelta(seconds=1)
    async with runtime.begin() as db:
        row = await binding(db)
        await set_live_scope(db, row.target, row.account)
        trade = (
            await db.execute(select(live_trades).where(live_trades.c.id == trade_id))
        ).one()
        stop = next(
            order
            for order in await recorded_orders(db, trade_id)
            if order.client_id == stop_id
        )
        await apply_order_readback(
            db, row, trade, stop, ExchangeEvidence(order=spot.orders[stop_id], fills=())
        )
        intent = await store_intent(
            db, row, trade_id, trade.symbol, "exit", quantity, D(110)
        )
        await spot.submit(
            trade.symbol, intent.client_id, "SELL", "LIMIT", quantity, limit=D(110)
        )
        order = spot.orders[intent.client_id]
        evidence = ExchangeEvidence(
            order=order,
            fills=tuple(
                FillValue(fill=fill, fee_value=D(0))
                for fill in spot.trades[order.exchange_id]
            ),
        )
        recorded = next(
            value
            for value in await recorded_orders(db, trade_id)
            if value.client_id == intent.client_id
        )
        await apply_order_readback(db, await binding(db), trade, recorded, evidence)
        state = project_position(trade, await recorded_orders(db, trade_id))
        if state.position.quantity:
            state = state.model_copy(
                update={"status": "residual", "protection": "none"}
            )
        await save_trade(db, trade_id, state)
    return state


@pytest.mark.parametrize("environment", ["live", "paper"])
async def test_owner_reconciles_retained_residual_with_subsequent_managed_history(
    recovery_db, client, monkeypatch, environment
):
    runtime, migration, spot = recovery_db
    assert (await login(client)).status_code == 204
    await observe(runtime, spot)
    assert (await switch_live(client)).status_code == 200
    trade_id, stop_id = await seed_position(runtime, migration, spot)
    prior = await settle_fixture_position(runtime, spot, trade_id, stop_id, D(".9"))
    assert prior.status == "residual" and prior.position.quantity == D(".1")
    spot.now += timedelta(seconds=1)
    later_id, later_stop = await seed_position(
        runtime, migration, spot, candidate="later-trade", starting_free=spot.free
    )
    body = {**await request_scope(client), "trade_id": str(trade_id), "order_id": "7"}
    endpoint = "/api/live/recovery"
    concurrent = await client.post(endpoint, headers=HEADERS, json=body)
    assert (
        concurrent.status_code == 409
        and concurrent.json()["detail"]["code"] == "live_recovery_working_orders"
    )
    later = await settle_fixture_position(runtime, spot, later_id, later_stop, D(1))
    assert later.status == "closed"

    if environment == "paper":
        assert (await observe(runtime, spot)).reason is None
        response = await client.post(
            "/api/trading-mode",
            headers=HEADERS,
            json={
                "environment": "paper",
                "operation_mode": "manual",
                "expected_revision": body["mode_revision"],
                "confirmed": True,
            },
        )
        assert response.status_code == 200, response.text
        body.update(await request_scope(client))
    spot.now += timedelta(seconds=1)
    await spot.submit(
        "BTCUSDT", "manual-residual-sale", "SELL", "LIMIT", D(".1"), limit=D(120)
    )
    base_fee = environment == "paper"
    if base_fee:
        (sale,) = spot.trades[7]
        spot.cash += sale.fee
        spot.free -= D(".001")
        spot.trades[7] = (
            sale.model_copy(update={"fee": D(".001"), "fee_asset": "BTC"}),
        )
    assert (await observe(runtime, spot)).reason == "live_balances_unreconciled"
    if environment == "paper":
        assert (await switch_live(client)).status_code == 409
    before = (await client.get("/api/live")).json()
    assert [row["id"] for row in before["residuals"]] == [str(trade_id)]
    assert [fill["side"] for fill in before["residuals"][0]["fills"]] == ["buy", "sell"]

    original = spot.account
    ready, released = asyncio.Event(), asyncio.Event()

    async def delayed_account():
        evidence = await original()
        ready.set()
        await released.wait()
        return evidence

    monkeypatch.setattr(spot, "account", delayed_account)
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        response = tasks.create_task(client.post(endpoint, headers=HEADERS, json=body))
        await ready.wait()
        async with migration.begin() as db:
            await db.execute(
                live_trades.update()
                .where(live_trades.c.id == later_id)
                .values(active=True)
            )
        released.set()
    raced = response.result()
    assert (
        raced.status_code == 409
        and raced.json()["detail"]["code"] == "live_recovery_working_orders"
    )
    monkeypatch.setattr(spot, "account", original)
    async with migration.begin() as db:
        await db.execute(
            live_trades.update()
            .where(live_trades.c.id == later_id)
            .values(active=False)
        )

    response = await client.post(endpoint, headers=HEADERS, json=body)
    assert response.status_code == 204, response.text
    assert (await client.post(endpoint, headers=HEADERS, json=body)).status_code == 409
    if environment == "paper":
        assert (await switch_live(client)).status_code == 200
    after = (await client.get("/api/live")).json()
    assert after["reason"] is None and after["residuals"] == []
    closed = next(row for row in after["trades"] if row["id"] == str(trade_id))
    assert closed["status"] == "closed" and D(closed["quantity"]) == 0
    assert [fill["side"] for fill in closed["fills"]] == ["buy", "sell", "sell"]
    assert D(closed["proceeds"]) == (D("110.901") if base_fee else D("110.889"))

    async with migration.connect() as db:
        states = {
            row.id: PositionState.model_validate(row.state)
            for row in await db.execute(select(live_trades))
        }
        snapshot = LiveSnapshot.model_validate(
            await db.scalar(select(live_account.c.snapshot))
        )
    assert states[later_id] == later
    assert states[trade_id].realizations[:-1] == prior.realizations
    assert states[trade_id].realizations[-1].net == (
        D("1.87") if base_fee else D("1.978")
    )
    assert (
        snapshot.expected_assets["BTC"]
        == spot.free
        == (D(".199") if base_fee else D("0.2"))
    )
    assert snapshot.expected_usdt == spot.cash
    assert snapshot.realized_gains == states[trade_id].realized + later.realized
    assert spot.events == ["BUY LIMIT", "SELL STOP_LOSS", "SELL LIMIT"] * 2 + [
        "SELL LIMIT"
    ]


async def test_live_status_pages_residuals_with_stable_anchor(recovery_db, client):
    runtime, migration, spot = recovery_db
    assert (await client.get("/api/live")).status_code == 401
    assert (await login(client)).status_code == 204
    await observe(runtime, spot)
    assert (await switch_live(client)).status_code == 200
    trade_id, stop_id = await seed_position(runtime, migration, spot)
    await settle_fixture_position(runtime, spot, trade_id, stop_id, D(".9"))
    async with migration.begin() as db:
        template = dict((await db.execute(select(live_trades))).one()._mapping)
        await db.execute(
            live_trades.insert(),
            [
                {**template, "id": uuid4(), "candidate": f"older-residual-{index}"}
                for index in range(13)
            ],
        )
    first = (await client.get("/api/live")).json()
    assert len(first["residuals"]) == 12
    anchor = first["residuals"][-1]["id"]
    assert first["next_residual_before"] == anchor
    page = {"residual_before": anchor}
    second = (await client.get("/api/live", params=page)).json()
    assert len(second["residuals"]) == 2 and second["next_residual_before"] is None
    all_residuals = [*first["residuals"], *second["residuals"]]
    assert len({row["id"] for row in all_residuals}) == 14
    original = next(row for row in all_residuals if row["id"] == str(trade_id))
    assert [fill["side"] for fill in original["fills"]] == ["buy", "sell"]

    async with migration.begin() as db:
        anchor_state = await db.scalar(
            select(live_trades.c.state).where(live_trades.c.id == UUID(anchor))
        )
        await db.execute(
            live_trades.update()
            .where(live_trades.c.id == UUID(anchor))
            .values(state={**anchor_state, "status": "closed"})
        )
        if anchor != str(trade_id):
            await db.execute(
                live_trades.update()
                .where(live_trades.c.id == trade_id)
                .values(state={**template["state"], "status": "closed"})
            )
    result = (await client.get("/api/live", params=page)).json()
    assert result["residuals"] == [
        row for row in second["residuals"] if row["id"] != str(trade_id)
    ]
    journal_trade = next(row for row in result["trades"] if row["id"] == str(trade_id))
    assert [fill["side"] for fill in journal_trade["fills"]] == ["buy", "sell"]


async def test_owner_imports_one_complete_external_sell_and_reconciles_canceled_stop(
    recovery_db, client
):
    runtime, migration, spot = recovery_db
    assert (await login(client)).status_code == 204
    await observe(runtime, spot)
    assert (await switch_live(client)).status_code == 200
    trade_id, stop_id = await seed_position(runtime, migration, spot)
    endpoint = "/api/live/recovery"
    body = {**await request_scope(client), "trade_id": str(trade_id), "order_id": "3"}
    assert (await client.post(endpoint, json=body)).status_code == 403
    pending = await client.post(endpoint, headers=HEADERS, json=body)
    assert (
        pending.status_code == 409
        and pending.json()["detail"]["code"] == "live_recovery_working_orders"
    )

    spot.settle_cancel(stop_id)
    spot.now += timedelta(seconds=1)
    spot.free -= D("1.001")
    spot.cash += D(110)
    spot.orders["manual-sell"] = SpotOrder(
        symbol="BTCUSDT",
        orderId=3,
        clientOrderId="manual-sell",
        side="SELL",
        type="LIMIT",
        timeInForce="GTC",
        status="FILLED",
        origQty="1",
        executedQty="1",
        cummulativeQuoteQty="110",
        price="110",
        stopPrice="0",
    )
    sale = SpotFill(
        symbol="BTCUSDT",
        id=3,
        orderId=3,
        isBuyer=False,
        qty="1",
        price="110",
        quoteQty="110",
        commission=".001",
        commissionAsset="BTC",
        time=epoch_ms(spot.now),
    )
    spot.trades[3] = (sale,)
    spot.trades[4] = (sale.model_copy(update={"exchange_id": 4, "order_id": 4}),)
    ambiguous = await client.post(endpoint, headers=HEADERS, json=body)
    assert (
        ambiguous.status_code == 409
        and ambiguous.json()["detail"]["code"] == "live_recovery_order_unverified"
    )
    del spot.trades[4]
    spot.cash += D("0.01")
    unmatched = await client.post(endpoint, headers=HEADERS, json=body)
    assert (
        unmatched.status_code == 409
        and unmatched.json()["detail"]["code"] == "live_recovery_inventory_mismatch"
    )
    async with migration.connect() as db:
        assert sorted((await db.scalars(select(live_orders.c.status))).all()) == [
            "FILLED",
            "NEW",
        ]
    spot.cash -= D("0.01")
    result = await client.post(endpoint, headers=HEADERS, json=body)
    assert result.status_code == 204, result.text
    assert (await client.post(endpoint, headers=HEADERS, json=body)).status_code == 409

    status = (await client.get("/api/live")).json()
    assert status["reason"] is None
    [trade] = status["trades"]
    assert trade["status"] == "closed" and D(trade["realized"]) == D("9.79")
    assert trade["fills"][-1]["fee_asset"] == "BTC"
    assert spot.events == ["BUY LIMIT", "SELL STOP_LOSS"]
    async with migration.connect() as db:
        orders = (await db.execute(select(live_orders))).all()
        snapshot = LiveSnapshot.model_validate(
            await db.scalar(select(live_account.c.snapshot))
        )
    assert {order.exchange_id: order.status for order in orders} == {
        "1": "FILLED",
        "2": "CANCELED",
        "3": "FILLED",
    }
    assert snapshot.expected_assets["BTC"] == D("0.199")
    events = [
        row
        for row in await audit_rows(migration)
        if row.action == "live_owner_close_recovery"
    ]
    accepted = [row for row in events if row.outcome == "success"]
    assert len(accepted) == 1 and accepted[0].actor_id is not None
    assert accepted[0].details["exchange_order_id"] == "3"
