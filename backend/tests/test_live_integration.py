import asyncio
import os
from dataclasses import replace
from datetime import timedelta
from decimal import ROUND_FLOOR
from decimal import Decimal as D

import pytest
from app.api import live as api
from app.api import trading_modes as api_modes
from app.core.config import settings
from app.services import live_entries, live_store, live_worker
from app.services.auth import AuthService
from app.services.binance_spot import (
    ACTIVE,
    Book,
    Commissions,
    SpotAccount,
    SpotFill,
    SpotMissing,
    SpotOrder,
    SpotRejected,
    SpotUnavailable,
)
from app.services.live_account import set_live_scope
from app.services.live_market import LiveMarket
from app.services.market_store import market_writer
from app.services.opportunity_store import ClosedWindows
from app.services.paper_execution import BookSnapshot
from app.services.risk_engine import Policy, Protection, loss_windows
from app.services.risk_filters import Lot, Notional, Reference
from app.services.trading import Environment, set_trading_environment
from app.services.trading_modes import TradingModeService
from pydantic import SecretStr
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import DBAPIError

from scanner_fixtures import fixture_worker
from test_opportunities import NOW, scanner_db, switch_live
from test_phase_two import AUTH, HEADERS, audit_rows, client, databases, login, seeded
from test_risk_integration import risk_db, set_policy

__all__ = ["client", "databases", "risk_db", "scanner_db", "seeded"]
pytestmark = pytest.mark.skipif(
    not os.getenv("PHASE_TWO_TEST_DATABASE"), reason="Requires disposable PostgreSQL"
)
ZERO = D(0)


class FixtureSpot:
    target = "testnet"

    def __init__(self):
        self.orders: dict[str, SpotOrder] = {}
        self.trades: dict[int, tuple[SpotFill, ...]] = {}
        self.events: list[str] = []
        self.cash = D(1000)
        self.free = ZERO
        self.locked = ZERO
        self.drop_entry_response = True
        self.reject_protection = False
        self.stop_fills_on_cancel = False
        self.cancel_loses_response = False
        self.never_reaches_exchange = False
        self.third_asset_fee = False
        self.entry_stays_partial = False
        self.fee_quote_available = False
        self.zero_market_exits = 0
        self.partial_exit = False
        self.now = NOW
        self.bid: D | None = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def verify_permissions(self):
        return None

    async def account(self):
        return SpotAccount(
            uid=7381,
            canTrade=True,
            accountType="SPOT",
            balances=[
                {"asset": "USDT", "free": self.cash, "locked": ZERO},
                *(
                    {"asset": asset, "free": self.free, "locked": self.locked}
                    for asset in ("BTC", "ETH", "SOL", "ZEC")
                ),
            ],
        )

    async def open_orders(self):
        return tuple(order for order in self.orders.values() if order.status in ACTIVE)

    async def commissions(self, symbol):
        rates = {"maker": ".001", "taker": ".001", "seller": "0", "buyer": "0"}
        return Commissions(
            symbol=symbol,
            standardCommission=rates,
            specialCommission=dict.fromkeys(rates, "0"),
            taxCommission=dict.fromkeys(rates, "0"),
        )

    async def order(self, symbol, client_id, exchange_id=None):
        order = self.orders.get(client_id)
        if order is None:
            raise SpotMissing("Test venue has no matching order")
        assert order.symbol == symbol
        if exchange_id is not None:
            assert exchange_id == order.exchange_id
        return order

    async def order_activity(self, symbol, start, end):
        assert start < end
        assert self.never_reaches_exchange
        return (), ()

    async def book(self, symbol):
        if not self.fee_quote_available:
            raise SpotUnavailable("No test commission value")
        return Book(
            symbol=symbol,
            bidPrice="550.00",
            askPrice="550.01",
            bidQty="10",
            askQty="10",
        )

    async def fills(self, symbol, exchange_id):
        values = self.trades[exchange_id]
        assert all(value.symbol == symbol for value in values)
        return values

    async def submit(
        self, symbol, client_id, side, kind, quantity, *, limit=None, stop=None
    ):
        assert client_id not in self.orders
        order_id = len(self.orders) + 1
        self.events.append(side + " " + kind)
        if side == "BUY" and self.never_reaches_exchange:
            raise SpotUnavailable("Test request did not reach venue")
        executed = ZERO
        quote = ZERO
        status = "NEW"
        if side == "BUY":
            executed = (quantity / 2).quantize(D(".0001"), rounding=ROUND_FLOOR)
            assert executed > 0
            status = "PARTIALLY_FILLED" if self.entry_stays_partial else "EXPIRED"
            fill_price = limit
        elif kind == "STOP_LOSS":
            if self.reject_protection:
                raise SpotRejected("Test exchange rejected protection")
            assert self.locked == 0 and self.free >= quantity
            self.locked = quantity
            self.free -= quantity
        else:
            assert self.free >= quantity and not self.locked
            if kind == "MARKET" and self.zero_market_exits:
                self.zero_market_exits -= 1
                status = "EXPIRED"
            else:
                executed = quantity
                status = "FILLED"
                fill_price = limit or self.bid
                if kind == "LIMIT" and self.partial_exit:
                    executed -= D(".0001")
                    status = "EXPIRED"
        if executed:
            quote = executed * fill_price
            fee = quote * D(".001")
            fee_asset = "BNB" if side == "BUY" and self.third_asset_fee else "USDT"
            self.trades[order_id] = (
                SpotFill(
                    symbol=symbol,
                    id=order_id,
                    orderId=order_id,
                    isBuyer=side == "BUY",
                    qty=executed,
                    price=fill_price,
                    quoteQty=quote,
                    commission=fee,
                    commissionAsset=fee_asset,
                    time=int(self.now.timestamp() * 1000),
                ),
            )
            if side == "BUY":
                self.cash -= quote + (fee if fee_asset == "USDT" else ZERO)
                self.free += executed
            else:
                self.cash += quote - fee
                self.free -= executed
        self.orders[client_id] = SpotOrder(
            symbol=symbol,
            orderId=order_id,
            clientOrderId=client_id,
            side=side,
            type=kind,
            timeInForce="IOC" if kind == "LIMIT" else "GTC",
            status=status,
            origQty=quantity,
            executedQty=executed,
            cummulativeQuoteQty=quote,
            price=limit or ZERO,
            stopPrice=stop or ZERO,
        )
        if side == "BUY" and self.drop_entry_response:
            raise SpotUnavailable("Accepted test order lost its response")

    async def cancel(self, symbol, exchange_id):
        key, order = next(
            (key, row)
            for key, row in self.orders.items()
            if row.exchange_id == exchange_id
        )
        assert order.symbol == symbol and order.status == "NEW"
        self.events.append("CANCEL " + order.kind)
        if self.cancel_loses_response:
            raise SpotUnavailable("Test cancellation result is unknown")
        if self.stop_fills_on_cancel:
            quote = order.quantity * order.stop
            fee = quote * D(".001")
            self.trades[exchange_id] = (
                SpotFill(
                    symbol=symbol,
                    id=exchange_id,
                    orderId=exchange_id,
                    isBuyer=False,
                    qty=order.quantity,
                    price=order.stop,
                    quoteQty=quote,
                    commission=fee,
                    commissionAsset="USDT",
                    time=int(self.now.timestamp() * 1000),
                ),
            )
            self.orders[key] = order.model_copy(
                update={"status": "FILLED", "executed": order.quantity, "quote": quote}
            )
            self.cash += quote - fee
            self.locked = ZERO
            raise SpotUnavailable("Test stop filled before cancellation")
        self.settle_cancel(key)

    def settle_cancel(self, key):
        order = self.orders[key]
        self.orders[key] = order.model_copy(
            update={"status": "CANCELED", "client_id": "cancel-identifier"}
        )
        self.free += self.locked
        self.locked = ZERO


@pytest.fixture
async def live_db(risk_db, monkeypatch):
    runtime, migration = risk_db
    spot = FixtureSpot()
    monkeypatch.setattr(settings, "binance_spot_target", "testnet")
    monkeypatch.setattr(
        settings, "binance_testnet_api_key", SecretStr("fixturetestkey")
    )
    monkeypatch.setattr(
        settings, "binance_testnet_api_secret", SecretStr("fixturetestsecret")
    )
    monkeypatch.setattr(api, "configured_client", lambda: spot)
    monkeypatch.setattr(api, "engine", runtime)
    monkeypatch.setattr(api, "auth", AuthService(runtime))
    modes = TradingModeService(runtime, reconcile=api_modes.reconcile_mode)
    monkeypatch.setattr(api_modes, "mode_service", modes)
    monkeypatch.setattr(api, "mode_service", modes)
    for module in (api, live_store, live_entries, live_worker):
        monkeypatch.setattr(module, "utc_now", lambda: spot.now)
    async with migration.begin() as db:
        await db.execute(
            text("TRUNCATE live_account, live_proposals, live_trades, live_orders")
        )
    yield runtime, migration, spot
    async with migration.begin() as db:
        await db.execute(
            text("TRUNCATE live_account, live_proposals, live_trades, live_orders")
        )


def fixture_live_market(worker, spot, symbol):
    assert worker.feed is not None
    pair = worker.feed.pairs[symbol]
    assert pair.book is not None
    bid = spot.bid or pair.book.executable_bid()
    assert bid is not None and pair.risk_rules is not None
    ask = bid + D(".02")
    rules = pair.risk_rules.model_copy(
        update={
            "observed_at": spot.now,
            "order_types": ("LIMIT", "MARKET", "STOP_LOSS"),
            "market_quantity": Lot(minimum=D(".0001"), maximum=D(100), step=D(".0001")),
            "notionals": (Notional(minimum=D(1), market_minimum=True, minutes=0),),
            "reference": Reference(
                checked_at=spot.now, last_price=bid, last_at=spot.now
            ),
        }
    )
    book = BookSnapshot(
        sequence=len(spot.events) + 1,
        observed_at=spot.now,
        bids=((bid, D(1000)),),
        asks=((ask, D(1000)),),
        ask_depth=D(100_000),
        bid_depth=D(100_000),
        spread_bps=D(2),
    )
    return LiveMarket(symbol.removesuffix("USDT"), book, rules, bid, 5, 100)


@pytest.mark.parametrize(
    "scenario",
    [
        "daily",
        "both",
        "current_week",
        "drawdown",
        "blocked_preview",
        "blocked_approval",
    ],
)
async def test_live_loss_windows_require_qualified_signed_entry(
    live_db, client, monkeypatch, scenario
):
    runtime, migration, spot = live_db
    assert (await login(client)).status_code == 204
    await live_worker.live_cycle(runtime, spot, ClosedWindows())
    assert (await switch_live(client)).status_code == 200
    risk = (await client.get("/api/risk")).json()
    assert (
        await set_policy(
            client,
            risk,
            opening_usdt="1000",
            daily_cap="20",
            weekly_cap="50",
            max_drawdown=".25",
        )
    ).status_code == 200

    day, week = loss_windows(spot.now)
    latch = Protection(day=day - timedelta(days=1), daily_limit=D(20), daily_loss=D(20))
    if scenario != "daily":
        latch = latch.model_copy(
            update={
                "week": week
                if scenario == "current_week"
                else week - timedelta(days=7),
                "weekly_limit": D(50),
                "weekly_loss": D(50),
            }
        )
    if scenario == "drawdown":
        latch = latch.model_copy(
            update={
                "drawdown": True,
                "drawdown_limit": D(".25"),
                "drawdown_value": D(".3"),
            }
        )
    async with migration.begin() as db:
        await db.execute(
            text(
                "UPDATE risk_control SET protection=:latch WHERE environment='live'"
            ).bindparams(bindparam("latch", type_=JSONB)),
            {"latch": latch.model_dump(mode="json")},
        )

    async def control():
        async with migration.connect() as db:
            return (
                await db.execute(
                    text("""
                SELECT protection, last_reasons, last_decisions
                FROM risk_control WHERE environment='live'
                """)
                )
            ).one()

    protection_available = scenario != "blocked_preview"
    async with market_writer(runtime) as writer:
        worker = await fixture_worker(writer, lambda: spot.now)
        await worker.persist_snapshot(writer)
        prior = await control()
        assert Protection.model_validate(prior.protection) == latch

        async def signed_market(_client, symbol):
            market = fixture_live_market(worker, spot, symbol)
            return replace(
                market,
                rules=market.rules.model_copy(
                    update={"max_orders": 5, "max_exchange_orders": 100}
                ),
                max_algo_orders=5 if protection_available else 0,
            )

        monkeypatch.setattr(live_entries, "market_evidence", signed_market)
        candidates = (await client.get("/api/live")).json()["candidates"]
        signal = next(
            item["signal_id"] for item in candidates if item["symbol"] == "ETHUSDT"
        )
        request = {"signal_id": signal}
        preview = await client.post("/api/live/review", headers=HEADERS, json=request)
        assert await control() == prior
        assert spot.events == []
        preview_denials = {
            "current_week": "weekly_loss_limit",
            "drawdown": "capital_protection",
            "blocked_preview": "live_protection_unavailable",
        }
        if scenario in preview_denials:
            assert preview.status_code == 409, preview.text
            assert preview.json()["detail"]["code"] == preview_denials[scenario]
            return

        assert preview.status_code == 200, preview.text
        protection_available = scenario != "blocked_approval"
        approval = await client.post(
            "/api/live/decision",
            headers=HEADERS,
            json={**request, "revision": preview.json()["revision"], "approve": True},
        )
        if scenario == "blocked_approval":
            assert approval.status_code == 409, approval.text
            assert approval.json()["detail"]["code"] == "live_protection_unavailable"
            assert await control() == prior
            assert spot.events == []
            return

        assert approval.status_code == 200, approval.text
        current = await control()
        assert Protection.model_validate(current.protection) == Protection()
        assert current.last_reasons == prior.last_reasons
        assert current.last_decisions == prior.last_decisions
        assert spot.events == ["BUY LIMIT"]
        audit = {
            row.action: row
            for row in await audit_rows(migration)
            if row.action
            in {"entry_risk_loss_windows_recovered", "live_owner_approval"}
        }
        recovery = audit["entry_risk_loss_windows_recovered"]
        assert recovery.actor_id == audit["live_owner_approval"].actor_id == 1
        assert recovery.correlation_id == audit["live_owner_approval"].correlation_id


@pytest.mark.parametrize(
    "exit_case",
    [
        "target",
        "stop_race",
        "rejected_protection",
        "absent",
        "third_asset_fee",
        "cancel_pending",
        "expired_unsent",
        "replacement_invalid",
        "repeated_stop_breach",
        "mode_change",
        "session_revoked",
        "session_expired",
        "concurrent_rejection",
        "readback_write_failure",
        "partial_exit",
    ],
)
async def test_live_manual_timeout_reconciles_partial_fill_and_protects_then_exits(
    live_db, client, monkeypatch, exit_case
):
    runtime, migration, spot = live_db
    spot.reject_protection = exit_case == "rejected_protection"
    spot.stop_fills_on_cancel = exit_case == "stop_race"
    spot.cancel_loses_response = exit_case == "cancel_pending"
    spot.never_reaches_exchange = exit_case == "absent"
    spot.third_asset_fee = exit_case == "third_asset_fee"
    spot.entry_stays_partial = spot.third_asset_fee
    spot.partial_exit = exit_case == "partial_exit"
    assert (await client.get("/api/live")).status_code == 401
    assert (await login(client)).status_code == 204
    windows = ClosedWindows()
    await live_worker.live_cycle(runtime, spot, windows)
    assert (await switch_live(client)).status_code == 200
    risk = (await client.get("/api/risk")).json()
    assert (
        await set_policy(
            client,
            risk,
            opening_usdt="1000",
            daily_cap="20",
            weekly_cap="50",
            max_drawdown=".25",
        )
    ).status_code == 200

    async with market_writer(runtime) as writer:
        worker = await fixture_worker(writer, lambda: spot.now)
        await worker.persist_snapshot(writer)
        assert worker.feed is not None

        async def fixture_market(_client, symbol):
            return fixture_live_market(worker, spot, symbol)

        monkeypatch.setattr(live_entries, "market_evidence", fixture_market)
        monkeypatch.setattr(live_worker, "market_evidence", fixture_market)
        status = (await client.get("/api/live")).json()
        assert status["target"] == "testnet" and D(status["available_usdt"]) == 1000
        candidate = next(
            item for item in status["candidates"] if item["symbol"] == "ETHUSDT"
        )
        preview = {"signal_id": candidate["signal_id"]}
        assert (await client.post("/api/live/review", json=preview)).status_code == 403
        response = await client.post("/api/live/review", headers=HEADERS, json=preview)
        assert response.status_code == 200, response.text
        offer = response.json()
        payload = {**preview, "revision": offer["revision"], "approve": True}
        if exit_case in {
            "mode_change",
            "session_revoked",
            "session_expired",
            "concurrent_rejection",
        }:
            fetching, resume = asyncio.Event(), asyncio.Event()

            async def pause_market_evidence(*args):
                fetching.set()
                await resume.wait()
                return await fixture_market(*args)

            monkeypatch.setattr(live_entries, "market_evidence", pause_market_evidence)
            async with asyncio.timeout(10), asyncio.TaskGroup() as group:
                approval = group.create_task(
                    client.post("/api/live/decision", headers=HEADERS, json=payload)
                )
                await fetching.wait()
                if exit_case == "mode_change":
                    revision = (await client.get("/api/trading-mode")).json()[
                        "revision"
                    ]
                    change = await client.post(
                        "/api/trading-mode",
                        headers=HEADERS,
                        json={
                            "environment": "paper",
                            "operation_mode": "manual",
                            "expected_revision": revision,
                            "confirmed": True,
                        },
                    )
                    assert change.status_code == 200, change.text
                elif exit_case == "session_revoked":
                    logout = await client.post(AUTH + "/logout", headers=HEADERS)
                    assert logout.status_code == 204, logout.text
                elif exit_case == "session_expired":
                    async with migration.begin() as db:
                        await db.execute(
                            text(
                                "UPDATE sessions SET "
                                "created_at = clock_timestamp() - interval '1 hour', "
                                "last_activity_at = "
                                "clock_timestamp() - interval '31 minutes'"
                            )
                        )
                else:
                    rejection_payload = {**payload, "approve": False}
                    rejected = await client.post(
                        "/api/live/decision", headers=HEADERS, json=rejection_payload
                    )
                    assert rejected.status_code == 200, rejected.text
                resume.set()

            blocked = approval.result()
            if exit_case == "concurrent_rejection":
                assert blocked.status_code == 409, blocked.text
                assert blocked.json()["detail"] == {"code": "live_proposal_consumed"}
                replay = await client.post(
                    "/api/live/decision", headers=HEADERS, json=rejection_payload
                )
                assert replay.status_code == 200 and replay.json() == rejected.json()

                async def unexpected_evidence(*_):
                    pytest.fail("A consumed proposal fetched new exchange evidence")

                monkeypatch.setattr(live_entries, "entry_evidence", unexpected_evidence)
                conflict = await client.post(
                    "/api/live/decision", headers=HEADERS, json=payload
                )
                assert conflict.status_code == 409, conflict.text
                assert conflict.json()["detail"] == {"code": "live_proposal_consumed"}
                expected_outcomes = ["denied", "denied", "rejected"]
                denial_reason = "live_proposal_consumed"
            elif exit_case == "mode_change":
                assert blocked.status_code == 409, blocked.text
                assert blocked.json()["detail"] == {"code": "live_proposal_changed"}
                expected_outcomes = ["denied"]
                denial_reason = "live_proposal_changed"
            else:
                assert blocked.status_code == 401, blocked.text
                expected_outcomes = ["denied"]
                denial_reason = "live_session_changed"

            decisions = [
                row
                for row in await audit_rows(migration)
                if row.action == "live_owner_approval"
            ]
            assert sorted(row.outcome for row in decisions) == expected_outcomes
            assert all(
                row.actor_id == 1
                and row.correlation_id
                and row.target == preview["signal_id"]
                and row.details == {"reason": denial_reason}
                for row in decisions
                if row.outcome == "denied"
            )
            async with migration.connect() as db:
                assert await db.scalar(text("SELECT count(*) FROM live_orders")) == 0
                assert await db.scalar(text("SELECT count(*) FROM live_trades")) == (
                    exit_case == "concurrent_rejection"
                )
            assert spot.events == []
            return

        results = await asyncio.gather(
            *(
                client.post("/api/live/decision", headers=HEADERS, json=payload)
                for _ in range(2)
            )
        )
        assert all(response.status_code == 200 for response in results), [
            r.text for r in results
        ]
        assert results[0].json() == results[1].json()
        assert spot.events == ["BUY LIMIT"]
        async with migration.connect() as db:
            assert (
                await db.scalar(text("SELECT status FROM live_orders")) == "SUBMITTED"
            )
        if spot.never_reaches_exchange:
            spot.now += timedelta(seconds=31)
            await live_worker.live_cycle(runtime, spot, windows)
            assert (await client.get("/api/live")).json()["trades"][0][
                "status"
            ] == "unfilled"
            assert spot.events == ["BUY LIMIT"]
            return

        if exit_case == "readback_write_failure":
            apply_readback = live_worker.apply_order_readback

            async def abort_readback(db, *args):
                await apply_readback(db, *args)
                await db.execute(text("SELECT 1 / 0"))

            with monkeypatch.context() as failure:
                failure.setattr(live_worker, "apply_order_readback", abort_readback)
                with pytest.raises(DBAPIError) as aborted:
                    await live_worker.live_cycle(runtime, spot, windows)
            assert aborted.value.orig.sqlstate == "22012"
            assert spot.events == ["BUY LIMIT"]
            async with migration.connect() as db:
                row = (
                    await db.execute(text("SELECT status, evidence FROM live_orders"))
                ).one()
                expected_usdt = await db.scalar(
                    text("SELECT snapshot->>'expected_usdt' FROM live_account")
                )
            assert row == ("SUBMITTED", {})
            assert D(expected_usdt) == 1000

        if exit_case == "expired_unsent":
            submit_once = live_worker.submit_once
            unsent = 0

            async def expire_first_two_stops(
                database, venue, account, intent, deadline
            ):
                nonlocal unsent
                if intent.role == "stop" and unsent < 2:
                    deadline = spot.now - timedelta(seconds=1)
                    unsent += 1
                await submit_once(database, venue, account, intent, deadline)

            monkeypatch.setattr(live_worker, "submit_once", expire_first_two_stops)
            await live_worker.live_cycle(runtime, spot, windows)
            await live_worker.live_cycle(runtime, spot, windows)
            assert unsent == 2
            assert spot.events == ["BUY LIMIT"]
            async with migration.connect() as db:
                assert (
                    await db.scalar(
                        text("SELECT count(*) FROM live_orders WHERE status = 'UNSENT'")
                    )
                    == 2
                )

        await live_worker.live_cycle(runtime, spot, windows)
        if spot.entry_stays_partial:
            entering = (await client.get("/api/live")).json()["trades"][0]
            assert entering["status"] == "entering"
            assert D(entering["quantity"]) > 0
            assert spot.events == ["BUY LIMIT", "SELL STOP_LOSS"]
            entry = next(
                key for key, order in spot.orders.items() if order.side == "BUY"
            )
            spot.orders[entry] = spot.orders[entry].model_copy(
                update={"status": "EXPIRED"}
            )
        await live_worker.live_cycle(runtime, spot, windows)
        holding = (await client.get("/api/live")).json()["trades"][0]
        if spot.reject_protection:
            assert holding["status"] == "open"
            assert holding["protection"] == "unverified"
            assert holding["alert"] == "live_protection_unavailable"
            assert spot.events == ["BUY LIMIT", "SELL STOP_LOSS"]
            assert not (await client.get("/api/live")).json()["candidates"]
            return
        assert holding["protection"] == "verified", holding
        assert D(holding["quantity"]) < D(offer["sizing"]["quantity"])
        assert spot.events == ["BUY LIMIT", "SELL STOP_LOSS"]
        if exit_case in {"expired_unsent", "readback_write_failure"}:
            return
        if spot.third_asset_fee:
            assert holding["alert"] == "live_fee_valuation_unavailable"
            assert holding["realized"] is None
            assert holding["quantity"] == entering["quantity"]
            spot.fee_quote_available = True
            await live_worker.live_cycle(runtime, spot, windows)
            await live_worker.live_cycle(runtime, spot, windows)
            assert (
                D((await client.get("/api/live")).json()["trades"][0]["realized"]) == 0
            )
            return

        if exit_case == "repeated_stop_breach":
            trigger = D(holding["stop"])
            spot.zero_market_exits = 2
            spot.bid = trigger + D("1")

            async def defensive_once(_db, _trade, state, *_):
                return state.model_copy(update={"next_action": "defensive"}), Policy()

            position_policy = live_worker.position_policy
            monkeypatch.setattr(live_worker, "position_policy", defensive_once)
            await live_worker.live_cycle(runtime, spot, windows)
            monkeypatch.setattr(live_worker, "position_policy", position_policy)
            assert spot.events[-1] == "CANCEL STOP_LOSS"
            await live_worker.live_cycle(runtime, spot, windows)
            assert spot.events.count("SELL MARKET") == 1

            spot.bid = trigger - D(".01")
            await live_worker.live_cycle(runtime, spot, windows)
            assert spot.events.count("SELL MARKET") == 2
            await live_worker.live_cycle(runtime, spot, windows)
            assert spot.events.count("SELL MARKET") == 2

            spot.bid = trigger + D("1")
            await live_worker.live_cycle(runtime, spot, windows)
            await live_worker.live_cycle(runtime, spot, windows)
            assert (await client.get("/api/live")).json()["trades"][0][
                "protection"
            ] == "verified"
            restored = next(
                key for key, order in spot.orders.items() if order.status == "NEW"
            )
            order = spot.orders[restored]
            spot.settle_cancel(restored)
            spot.orders[restored] = order.model_copy(update={"status": "EXPIRED"})
            spot.bid = trigger - D(".01")
            await live_worker.live_cycle(runtime, spot, windows)
            assert spot.events.count("SELL MARKET") == 3
            await live_worker.live_cycle(runtime, spot, windows)
            assert (await client.get("/api/live")).json()["trades"][0][
                "status"
            ] == "closed"
            return

        if exit_case == "replacement_invalid":
            original_stop = D(holding["stop"])
            next_stop = ((original_stop + D(holding["target"])) / 2).quantize(D(".001"))

            async def tighten(_db, _trade, state, *_):
                return state.model_copy(
                    update={
                        "next_action": "tighten",
                        "next_stop": next_stop,
                        "next_target": D(holding["target"]),
                    }
                ), Policy()

            monkeypatch.setattr(live_worker, "position_policy", tighten)

        spot.bid = D(holding["target"]) + D(".01")
        spot.now += timedelta(seconds=1)
        await live_worker.live_cycle(runtime, spot, windows)
        if exit_case == "replacement_invalid":
            assert spot.events[-1] == "CANCEL STOP_LOSS"
            spot.bid = (original_stop + next_stop) / 2
            await live_worker.live_cycle(runtime, spot, windows)
            restored = next(
                order for order in spot.orders.values() if order.status == "NEW"
            )
            assert restored.kind == "STOP_LOSS" and restored.stop == original_stop
            return
        if spot.cancel_loses_response:
            assert (await client.get("/api/live")).json()["trades"][0][
                "protection"
            ] == "cancel_pending"
            await live_worker.live_cycle(runtime, spot, windows)
            assert spot.events.count("CANCEL STOP_LOSS") == 1
            stop = next(
                key for key, order in spot.orders.items() if order.kind == "STOP_LOSS"
            )
            spot.settle_cancel(stop)
            spot.bid = D(holding["target"]) - D("1")
            await live_worker.live_cycle(runtime, spot, windows)
            assert spot.events == [
                "BUY LIMIT",
                "SELL STOP_LOSS",
                "CANCEL STOP_LOSS",
                "SELL STOP_LOSS",
            ]
            return
        await live_worker.live_cycle(runtime, spot, windows)
        if spot.partial_exit:
            await live_worker.live_cycle(runtime, spot, windows)
            status = (await client.get("/api/live")).json()
            assert status["trades"] == []
            residual = status["residuals"][0]
            assert residual["status"] == "residual"
            assert D(residual["quantity"]) == spot.free == D(".0001")
            assert [fill["side"] for fill in residual["fills"]] == ["buy", "sell"]
            assert spot.events == [
                "BUY LIMIT",
                "SELL STOP_LOSS",
                "CANCEL STOP_LOSS",
                "SELL LIMIT",
            ]
            return
        if exit_case == "target":
            async with runtime.begin() as db:
                await live_store.bound_scope(db, "testnet", "7381")
                open_trade = await live_store.active_trade(db)
                order = next(
                    row
                    for row in await live_store.recorded_orders(db, open_trade.id)
                    if row.role == "exit"
                )
            evidence = await live_worker.inspect_order(spot, order, "ETH")
            async with runtime.begin() as db:
                scope = await live_store.bound_scope(db, "testnet", "7381")
                previous_high = scope.high_water_usdt
                await live_store.apply_order_readback(
                    db, scope, open_trade, order, evidence
                )
            # A new worker may see the fill's cash before rebuilding the position.
            async with runtime.begin() as db:
                await live_store.save_account_observation(
                    db,
                    "testnet",
                    await spot.account(),
                    await spot.open_orders(),
                    spot.now,
                )
                scope = await live_store.bound_scope(db, "testnet", "7381")
                assert scope.high_water_usdt == previous_high
        await live_worker.live_cycle(runtime, spot, windows)
        closed = (await client.get("/api/live")).json()["trades"][0]
        assert closed["status"] == "closed", closed
        if exit_case == "target":
            replay = await client.post(
                "/api/live/decision", headers=HEADERS, json=payload
            )
            assert replay.status_code == 200 and replay.json() == results[0].json()
            conflict = await client.post(
                "/api/live/decision",
                headers=HEADERS,
                json={**payload, "approve": False},
            )
            assert conflict.status_code == 409, conflict.text
            assert conflict.json()["detail"] == {"code": "live_proposal_consumed"}
        assert D(closed["quantity"]) == 0
        assert [fill["side"] for fill in closed["fills"]] == ["buy", "sell"]
        assert all(D(fill["fee"]) > 0 for fill in closed["fills"])
        expected = ["BUY LIMIT", "SELL STOP_LOSS", "CANCEL STOP_LOSS"]
        if exit_case == "target":
            expected.append("SELL LIMIT")
        assert spot.events == expected
        assert D(closed["realized"]) == spot.cash - D(1000)
        async with migration.connect() as db:
            high_water = await db.scalar(
                text("SELECT high_water_usdt FROM live_account")
            )
        assert high_water <= max(
            D(1000),
            spot.cash,
            D(1000) + D(holding["quantity"]) * (spot.bid - D(holding["average_entry"])),
        )


async def test_live_worker_leadership_allows_market_publication(live_db, monkeypatch):
    runtime, _, spot = live_db
    started = asyncio.Event()
    live_cycle = live_worker.live_cycle

    async def announce_cycle(*args):
        await live_cycle(*args)
        started.set()

    monkeypatch.setattr(live_worker, "live_cycle", announce_cycle)
    leader = asyncio.create_task(live_worker.run_live_worker(runtime, spot))
    try:
        async with asyncio.timeout(10):
            await started.wait()
            async with market_writer(runtime) as writer:
                assert writer is not None
                assert await writer.save_status(
                    "connected", spot.now, [], [], still_connected=lambda: True
                )
    finally:
        leader.cancel()
        await asyncio.gather(leader, return_exceptions=True)


async def test_live_account_binding_and_rows_are_default_deny(live_db):
    runtime, migration, spot = live_db
    await live_worker.live_cycle(runtime, spot, ClosedWindows())
    async with runtime.begin() as db:
        assert await db.scalar(text("SELECT COUNT(*) FROM live_account")) == 0
        await set_trading_environment(db, Environment.PAPER)
        assert await db.scalar(text("SELECT COUNT(*) FROM live_account")) == 0
        await set_live_scope(db, "production", "7381")
        assert not (
            await db.execute(text("UPDATE live_account SET snapshot='{}'"))
        ).rowcount
        await set_live_scope(db, "testnet", "9999")
        assert not (
            await db.execute(text("UPDATE live_account SET snapshot='{}'"))
        ).rowcount
        await set_live_scope(db, "testnet", "7381")
        assert await db.scalar(text("SELECT target FROM live_account")) == "testnet"
        with pytest.raises(DBAPIError):
            async with db.begin_nested():
                await db.execute(text("UPDATE live_account SET account='1234'"))
    async with migration.connect() as db:
        assert await db.scalar(text("SELECT COUNT(*) FROM live_account")) == 1
