import os
from datetime import datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.api import risk as api_risk
from app.services import live_entries, live_worker
from app.services.binance_spot import SpotFill, SpotOrder, SpotRejected, SpotUnavailable
from app.services.live_ledger import ExchangeEvidence, FillValue
from app.services.live_market import LiveMarket
from app.services.live_store import PositionState
from app.services.market_store import market_writer
from app.services.opportunity_store import ClosedWindows
from app.services.risk_engine import Policy
from app.services.risk_filters import Lot, Notional, PriceBand, Reference

from scanner_fixtures import fixture_worker
from test_live_integration import live_db
from test_opportunities import scanner_db, switch_live
from test_paper_execution import NOW, book, opening_position, rules, sizing
from test_phase_two import HEADERS, client, databases, login, seeded
from test_risk_integration import risk_db, set_policy

__all__ = ["client", "databases", "live_db", "risk_db", "scanner_db", "seeded"]


def filled_order(order_id, asset, side, kind, quantity, price, fee=0):
    symbol = f"{asset}USDT"
    quote = D(quantity) * D(price)
    order = SpotOrder(
        symbol=symbol,
        orderId=order_id,
        clientOrderId=f"test-{order_id}",
        side=side,
        type=kind,
        timeInForce="IOC" if kind == "LIMIT" else "GTC",
        status="FILLED",
        origQty=quantity,
        executedQty=quantity,
        cummulativeQuoteQty=quote,
        price=price if kind == "LIMIT" else 0,
        stopPrice=0,
    )
    fill = SpotFill(
        symbol=symbol,
        id=order_id,
        orderId=order_id,
        isBuyer=side == "BUY",
        qty=quantity,
        price=price,
        quoteQty=quote,
        commission=fee,
        commissionAsset=asset,
        time=int(NOW.timestamp() * 1000) + order_id,
    )
    return SimpleNamespace(
        symbol=symbol,
        role="entry" if side == "BUY" else "exit",
        status="FILLED",
        evidence=ExchangeEvidence(
            order=order, fills=(FillValue(fill=fill, fee_value=D(0)),)
        ),
    )


def test_live_external_base_fee_settles_full_sale_and_combines_matched_fill_values():
    trade = SimpleNamespace(
        state=PositionState(
            status="open",
            asset="BNB",
            sizing=sizing(),
            setup=D(97),
            strategy="breakout",
        ).model_dump(mode="json")
    )
    position = live_worker.project_position(
        trade,
        [
            filled_order(1, "BNB", "BUY", "LIMIT", 10, 100),
            filled_order(2, "BNB", "SELL", "MARKET", 6, 105, "0.1"),
            filled_order(3, "BNB", "SELL", "MARKET", 4, 110, "0.2"),
        ],
    )
    assert position.status == "closed"
    assert position.position.quantity == 0
    assert position.proceeds == 1070
    assert position.realized == D("37.5")
    assert [item.net for item in position.realizations] == [D("19.5"), D(18)]


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_latch", [None, "paper_stop_loss"])
async def test_live_bid_only_stop_dip_does_not_latch_over_later_target(
    monkeypatch, existing_latch
):
    status = SimpleNamespace(policy=Policy(), market=SimpleNamespace(complete=False))
    monkeypatch.setattr(live_worker, "risk_status", AsyncMock(return_value=status))
    monkeypatch.setattr(
        live_worker, "check_exit_candles", AsyncMock(return_value=(None, None))
    )
    windows = SimpleNamespace(read=AsyncMock(return_value={}))
    position = opening_position().model_copy(update={"exit_pending": existing_latch})
    state = PositionState(
        status="open",
        asset="BTC",
        sizing=sizing(),
        setup=D(97),
        strategy="breakout",
        position=position,
    )
    for step, bid in enumerate((94, 112), 1):
        now = NOW + timedelta(seconds=step)
        market = LiveMarket(
            "BTC", book(bid, at=now, sequence=step), rules(now), D(100), 5, 100
        )
        state, _ = await live_worker.position_policy(
            None,
            SimpleNamespace(instrument_id=1),
            state,
            None,
            market,
            windows,
            now,
            D(10),
        )
    assert state.next_action == "target"


@pytest.mark.asyncio
@pytest.mark.parametrize("prior_dust", [None, "exchange_min_notional"])
async def test_live_retries_target_when_sell_notional_filter_recovers(
    monkeypatch, prior_dust
):
    status = SimpleNamespace(policy=Policy(), market=SimpleNamespace(complete=False))
    monkeypatch.setattr(live_worker, "risk_status", AsyncMock(return_value=status))
    monkeypatch.setattr(
        live_worker, "check_exit_candles", AsyncMock(return_value=(None, None))
    )
    windows = SimpleNamespace(read=AsyncMock(return_value={}))
    position = opening_position().model_copy(update={"dust": prior_dust})
    state = PositionState(
        status="open",
        asset="BTC",
        sizing=sizing(),
        setup=D(97),
        strategy="breakout",
        position=position,
    )
    for step, minimum in enumerate((2000, 5), 1):
        now = NOW + timedelta(seconds=step)
        filters = rules(now).model_copy(
            update={
                "notionals": (
                    Notional(minimum=D(minimum), market_minimum=True, minutes=0),
                )
            }
        )
        market = LiveMarket(
            "BTC", book(112, at=now, sequence=step), filters, D(112), 5, 100
        )
        state, _ = await live_worker.position_policy(
            None,
            SimpleNamespace(instrument_id=1),
            state,
            None,
            market,
            windows,
            now,
            D(10),
        )
        assert state.position.dust is None
        assert state.position.exit_pending == "paper_take_profit"
        assert state.next_action == ("target" if step == 2 else None)


@pytest.mark.skipif(
    not os.getenv("PHASE_TWO_TEST_DATABASE"), reason="Requires disposable PostgreSQL"
)
@pytest.mark.parametrize(
    "scenario",
    [
        "stop_restore",
        "stale_mark",
        "residual_fee",
        "filter_resume",
        "price_band_resume",
    ],
)
async def test_live_position_reconciliation_after_market_or_fee_interruption(
    live_db, client, monkeypatch, scenario
):
    runtime, _, spot = live_db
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

    market_trading = True
    first_stop = scenario == "stop_restore"
    market_data_available = True
    market_minimum = D(5)
    sell_bands: tuple[PriceBand, ...] = ()
    can_sell_residual = False
    submit = spot.submit

    async def transient_stop(symbol, client_id, side, kind, quantity, **prices):
        nonlocal first_stop, market_trading
        if kind == "STOP_LOSS" and first_stop:
            first_stop = False
            market_trading = False
            raise SpotRejected("Test market temporarily closed", retryable=True)
        await submit(symbol, client_id, side, kind, quantity, **prices)
        if side == "SELL" and kind == "LIMIT" and scenario == "residual_fee":
            order = spot.orders[client_id]
            (fill,) = spot.trades[order.exchange_id]
            spot.cash += fill.fee
            spot.trades[order.exchange_id] = (
                fill.model_copy(update={"fee_asset": "BNB", "fee": D(".001")}),
            )

    async def symbol_assets(symbol):
        return {"ETHFIUSDT": ("ETHFI", "USDT"), "AAVEETH": ("AAVE", "ETH")}[symbol]

    async with market_writer(runtime) as writer:
        worker = await fixture_worker(writer, lambda: spot.now)
        await worker.persist_snapshot(writer)

        async def market(_client, symbol):
            if not market_data_available:
                raise SpotUnavailable("Test market mark is unavailable")
            if can_sell_residual:
                spot.now += timedelta(milliseconds=1)
            pair = worker.feed.pairs[symbol]
            bid = spot.bid or pair.book.executable_bid()
            quote = book(bid, at=spot.now)
            filters = rules(spot.now).model_copy(
                update={
                    "symbol": symbol,
                    "trading": market_trading,
                    "order_types": ("LIMIT", "MARKET", "STOP_LOSS"),
                    "notionals": (
                        Notional(
                            minimum=market_minimum, market_minimum=True, minutes=0
                        ),
                    ),
                    "sell_bands": sell_bands,
                    "reference": Reference(
                        checked_at=spot.now, last_price=bid, last_at=spot.now
                    ),
                }
            )
            if can_sell_residual:
                lot = Lot(minimum=D(".0001"), maximum=D(100), step=D(".0001"))
                filters = filters.model_copy(
                    update={
                        "quantity": lot,
                        "market_quantity": lot,
                        "base_precision": 4,
                    }
                )
            return LiveMarket(symbol.removesuffix("USDT"), quote, filters, bid, 5, 100)

        monkeypatch.setattr(spot, "submit", transient_stop)
        monkeypatch.setattr(spot, "symbol_assets", symbol_assets, raising=False)
        monkeypatch.setattr(live_entries, "market_evidence", market)
        monkeypatch.setattr(live_worker, "market_evidence", market)
        live = (await client.get("/api/live")).json()
        candidate = next(
            item for item in live["candidates"] if item["symbol"] == "ETHUSDT"
        )
        signal = {"signal_id": candidate["signal_id"]}
        response = await client.post("/api/live/review", headers=HEADERS, json=signal)
        assert response.status_code == 200, response.text
        response = await client.post(
            "/api/live/decision",
            headers=HEADERS,
            json={**signal, "revision": response.json()["revision"], "approve": True},
        )
        assert response.status_code == 200, response.text

        if scenario != "stop_restore":
            await live_worker.live_cycle(runtime, spot, windows)
            await live_worker.live_cycle(runtime, spot, windows)
            holding = (await client.get("/api/live")).json()["trades"][0]
            assert holding["protection"] == "verified", holding
            if scenario == "stale_mark":
                market_data_available = False
                original_mark_at = spot.now
                monkeypatch.setattr(api_risk, "utc_now", lambda: spot.now)
                spot.now += timedelta(seconds=15)
                with pytest.raises(SpotUnavailable):
                    await live_worker.live_cycle(runtime, spot, windows)
                account = (await client.get("/api/risk")).json()["account"]
                assert account["reconciled"]
                assert datetime.fromisoformat(account["expires_at"]) == (
                    original_mark_at + timedelta(seconds=20)
                )
                spot.now += timedelta(seconds=6)
                account = (await client.get("/api/risk")).json()["account"]
                assert not account["reconciled"]
                assert (await client.get("/api/live")).json()["reason"] == (
                    "live_position_valuation_unavailable"
                )
                with pytest.raises(SpotUnavailable):
                    await live_worker.live_cycle(runtime, spot, windows)
                account = (await client.get("/api/risk")).json()["account"]
                assert not account["reconciled"]
                assert (await client.get("/api/live")).json()["reason"] == (
                    "live_position_valuation_unavailable"
                )
                market_data_available = True
                await live_worker.live_cycle(runtime, spot, windows)
                assert (await client.get("/api/risk")).json()["account"]["reconciled"]
                return

            spot.bid = D(holding["target"]) + D(".25")
            if scenario in {"filter_resume", "price_band_resume"}:
                if scenario == "filter_resume":
                    market_minimum = D(2000)
                else:
                    sell_bands = (PriceBand(lower=D(1), upper=D("1.01"), minutes=0),)
                await live_worker.live_cycle(runtime, spot, windows)
                blocked = (await client.get("/api/live")).json()["trades"][0]
                assert blocked["protection"] == "verified"
                assert spot.events == ["BUY LIMIT", "SELL STOP_LOSS"]

                market_minimum = D(5)
                sell_bands = ()
                for _ in range(3):
                    await live_worker.live_cycle(runtime, spot, windows)
                sold = (await client.get("/api/live")).json()["trades"][0]
                assert sold["status"] == "closed"
                assert spot.events == [
                    "BUY LIMIT",
                    "SELL STOP_LOSS",
                    "CANCEL STOP_LOSS",
                    "SELL LIMIT",
                ]
                return

            spot.partial_exit = True
            for _ in range(3):
                await live_worker.live_cycle(runtime, spot, windows)
            unsettled = (await client.get("/api/live")).json()
            assert unsettled["trades"][0]["realized"] is None
            assert unsettled["residuals"] == []
            spot.fee_quote_available = True
            for _ in range(2):
                await live_worker.live_cycle(runtime, spot, windows)
            closed = (await client.get("/api/live")).json()
            assert closed["trades"] == []
            [residual] = closed["residuals"]
            assert D(residual["quantity"]) == D(".0001")
            assert residual["realized"] is not None
            assert spot.events == [
                "BUY LIMIT",
                "SELL STOP_LOSS",
                "CANCEL STOP_LOSS",
                "SELL LIMIT",
            ]
            can_sell_residual = True
            market_minimum = D(".001")
            await live_worker.live_cycle(runtime, spot, windows)
            [refreshed] = (await client.get("/api/live")).json()["residuals"]
            assert refreshed["alert"] == "live_residual_executable"
            return

        await live_worker.live_cycle(runtime, spot, windows)
        assert not first_stop and spot.events == ["BUY LIMIT"]
        spot.now += timedelta(seconds=6)
        await live_worker.live_cycle(runtime, spot, windows)
        assert (await client.get("/api/live")).json()["trades"][0][
            "protection"
        ] == "unverified"

        market_trading = True
        outside = filled_order(
            99, "ETHFI", "BUY", "LIMIT", 1, 100
        ).evidence.order.model_copy(
            update={
                "client_id": "unmanaged",
                "status": "NEW",
                "executed": D(0),
                "quote": D(0),
            }
        )
        spot.orders[outside.client_id] = outside
        await live_worker.live_cycle(runtime, spot, windows)
        await live_worker.live_cycle(runtime, spot, windows)
        holding = (await client.get("/api/live")).json()["trades"][0]
        assert holding["protection"] == "verified", holding
        assert spot.events == ["BUY LIMIT", "SELL STOP_LOSS"]

        spot.orders[outside.client_id] = outside.model_copy(
            update={"symbol": "AAVEETH"}
        )
        spot.bid = D(holding["target"]) + D(".03")
        await live_worker.live_cycle(runtime, spot, windows)
        blocked = (await client.get("/api/live")).json()["trades"][0]
        assert blocked["alert"] == "live_exposure_unreconciled"
        assert spot.events == ["BUY LIMIT", "SELL STOP_LOSS"]
