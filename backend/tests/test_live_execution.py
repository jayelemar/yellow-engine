import hmac
from datetime import UTC, datetime
from decimal import Decimal as D
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from app.core.config import Settings
from app.services import binance_spot
from app.services.binance_spot import (
    SpotAccount,
    SpotClient,
    SpotFill,
    SpotOrder,
    SpotRejected,
    SpotUnavailable,
)
from app.services.live_ledger import (
    FillValue,
    LiveIntent,
    check_exchange_order,
    ledger_totals,
)
from app.services.live_market import LiveMarket, market_evidence
from app.services.paper_execution import BookSnapshot
from app.services.risk_filters import Lot, Notional, SpotRules
from pydantic import SecretStr


class SpotResponseFixture:
    def __init__(self, body, status=200):
        self.status = status
        self.body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def json(self, **_):
        return self.body


def test_signed_account_preserves_unicode_assets_alongside_usdt():
    account = SpotAccount.model_validate(
        {
            "uid": 1,
            "canTrade": True,
            "accountType": "SPOT",
            "balances": [
                {"asset": "测试币", "free": "1.25", "locked": "0.5"},
                {"asset": "USDT", "free": "100", "locked": "0"},
            ],
        }
    )
    assert account.balance("测试币").total == D("1.75")
    assert account.balance("USDT").free == D(100)


def test_targets_use_only_their_credential_pair_and_disable_production_in_tests():
    production_key = SecretStr("fixtureproductionkey")
    production_secret = SecretStr("fixtureproductionsecret")
    testnet_key = SecretStr("fixturetestkey")
    testnet_secret = SecretStr("fixturetestsecret")
    settings = Settings(
        _env_file=None,
        app_env="testing",
        binance_spot_target="testnet",
        binance_spot_api_key=production_key,
        binance_spot_api_secret=production_secret,
        binance_testnet_api_key=None,
        binance_testnet_api_secret=None,
    )
    assert SpotClient.configured(settings) is None
    test_settings = settings.model_copy(
        update={
            "binance_testnet_api_key": testnet_key,
            "binance_testnet_api_secret": testnet_secret,
        }
    )
    client = SpotClient.configured(test_settings)
    assert client is not None and client.target == "testnet"
    assert (client._key, client._secret) == (testnet_key, testnet_secret)
    production = test_settings.model_copy(update={"binance_spot_target": "production"})
    assert SpotClient.configured(production) is None
    production = production.model_copy(update={"app_env": "production"})
    client = SpotClient.configured(production)
    assert client is not None and client.target == "production"
    assert (client._key, client._secret) == (production_key, production_secret)
    for field in ("binance_spot_api_key", "binance_spot_api_secret"):
        assert (
            SpotClient.configured(production.model_copy(update={field: None})) is None
        )


def fill_response(fill_id, *, symbol="BTCUSDT", order_id=11):
    return {
        "symbol": symbol,
        "id": fill_id,
        "orderId": order_id,
        "isBuyer": True,
        "qty": "0.001",
        "price": "100",
        "quoteQty": "0.1",
        "commission": "0",
        "commissionAsset": "BTC",
        "time": 1798600000123,
    }


@pytest.mark.parametrize(
    "last_page", [[fill_response(2005)], []], ids=["partial-page", "empty-page"]
)
async def test_fill_readback_paginates_order_trades_from_first_id(last_page):
    client = SpotClient("testnet", SecretStr("fixturekey"), SecretStr("fixturesecret"))
    pages = ([fill_response(i) for i in range(0, 2000, 2)], last_page)
    session = Mock()
    session.request.side_effect = [SpotResponseFixture(page) for page in pages]
    client._session = session

    fills = await client.fills("BTCUSDT", 11)

    assert [fill.exchange_id for fill in fills] == [
        fill["id"] for page in pages for fill in page
    ]
    for request, from_id in zip(
        session.request.call_args_list, ("0", "1999"), strict=True
    ):
        method, url = request.args
        assert method == "GET"
        assert url.path == "/api/v3/myTrades"
        assert url.query["symbol"] == "BTCUSDT"
        assert url.query["orderId"] == "11"
        assert url.query["fromId"] == from_id
        assert url.query["limit"] == "1000"


@pytest.mark.parametrize(
    "last_page",
    [
        [fill_response(999)],
        [fill_response(1001), fill_response(1001)],
        [fill_response(1001), fill_response(1000)],
        [fill_response(1000, order_id=12)],
        [fill_response(1000, symbol="ETHUSDT")],
        [fill_response("1000")],
        [fill_response(i) for i in range(1000, 2000)],
        [fill_response(i) for i in range(1000, 2001)],
    ],
    ids=[
        "below-cursor",
        "duplicate",
        "out-of-order",
        "wrong-order",
        "wrong-symbol",
        "malformed-id",
        "page-budget-exhausted",
        "oversized",
    ],
)
async def test_fill_readback_rejects_unverifiable_pages(last_page, monkeypatch):
    monkeypatch.setattr(binance_spot, "MAX_FILL_PAGES", 2)
    client = SpotClient("testnet", SecretStr("fixturekey"), SecretStr("fixturesecret"))
    session = Mock()
    session.request.side_effect = [
        SpotResponseFixture([fill_response(i) for i in range(1000)]),
        SpotResponseFixture(last_page),
    ]
    client._session = session

    with pytest.raises(SpotUnavailable):
        await client.fills("BTCUSDT", 11)


@pytest.mark.parametrize("order_id", [11, 12])
async def test_historical_order_queries_by_symbol_and_numeric_id(order_id):
    client = SpotClient("testnet", SecretStr("fixturekey"), SecretStr("fixturesecret"))
    session = Mock()
    session.request.return_value = SpotResponseFixture(
        {
            "symbol": "BTCUSDT",
            "orderId": order_id,
            "clientOrderId": "historical-id",
            "side": "BUY",
            "type": "LIMIT",
            "timeInForce": "IOC",
            "status": "EXPIRED",
            "origQty": "1",
            "executedQty": ".3",
            "cummulativeQuoteQty": "29.97",
            "price": "100",
            "stopPrice": "0",
        }
    )
    client._session = session
    if order_id == 11:
        assert (await client.order("BTCUSDT", exchange_id=11)).exchange_id == 11
    else:
        with pytest.raises(SpotUnavailable):
            await client.order("BTCUSDT", exchange_id=11)
    method, url = session.request.call_args.args
    assert method == "GET"
    assert url.path == "/api/v3/order"
    assert url.query["symbol"] == "BTCUSDT"
    assert url.query["orderId"] == "11"
    assert "origClientOrderId" not in url.query
    assert "signature" in url.query


@pytest.mark.parametrize("symbol", ["ETHBTC", "XRPBTC"])
async def test_symbol_assets_require_exact_identity_for_non_trading_pair(symbol):
    client = SpotClient("testnet", SecretStr("fixturekey"), SecretStr("fixturesecret"))
    session = Mock()
    session.request.return_value = SpotResponseFixture(
        {
            "symbols": [
                {
                    "symbol": "ETHBTC",
                    "baseAsset": "ETH",
                    "quoteAsset": "BTC",
                    "status": "BREAK",
                    "isSpotTradingAllowed": False,
                }
            ]
        }
    )
    client._session = session
    if symbol == "ETHBTC":
        assert await client.symbol_assets(symbol) == ("ETH", "BTC")
    else:
        with pytest.raises(SpotUnavailable):
            await client.symbol_assets(symbol)


def test_partial_buy_readback_uses_fee_asset_and_preserves_original_limits():
    intent = LiveIntent(
        client_id="ye-intent",
        symbol="BTCUSDT",
        role="entry",
        quantity=D(1),
        price=D(100),
    )
    order = SpotOrder(
        symbol="BTCUSDT",
        orderId=11,
        clientOrderId=intent.client_id,
        side="BUY",
        type="LIMIT",
        timeInForce="IOC",
        status="EXPIRED",
        origQty="1",
        executedQty=".3",
        cummulativeQuoteQty="29.97",
        price="100",
        stopPrice="0",
    )
    fills = (
        SpotFill(
            symbol="BTCUSDT",
            id=2,
            orderId=11,
            isBuyer=True,
            qty=".2",
            price="99.9",
            quoteQty="19.98",
            commission=".0002",
            commissionAsset="BTC",
            time=1798600000123,
        ),
        SpotFill(
            symbol="BTCUSDT",
            id=3,
            orderId=11,
            isBuyer=True,
            qty=".1",
            price="99.9",
            quoteQty="9.99",
            commission=".0001",
            commissionAsset="BNB",
            time=1798600000199,
        ),
    )
    check_exchange_order(intent, order, fills[::-1])
    totals = ledger_totals(
        (
            FillValue(fill=fills[0], fee_value=D(0)),
            FillValue(fill=fills[1], fee_value=D(".06")),
        ),
        "BTC",
    )
    assert (totals.base, totals.cash, totals.external_fees) == (
        D(".2998"),
        D("-29.97"),
        D(".06"),
    )
    with pytest.raises(SpotUnavailable, match="incomplete"):
        check_exchange_order(intent, order, fills[:1])
    with pytest.raises(SpotUnavailable, match="identity"):
        check_exchange_order(intent, order, (*fills, fills[0]))
    with pytest.raises(SpotUnavailable, match="identity"):
        check_exchange_order(intent, order, fills, exchange_id=44)


def test_cancel_readback_checks_the_previously_verified_exchange_identity():
    intent = LiveIntent(
        client_id="ye-stop",
        symbol="BTCUSDT",
        role="stop",
        quantity=D(".08"),
        price=D(95),
    )
    canceled = SpotOrder(
        symbol="BTCUSDT",
        orderId=12,
        clientOrderId="exchange-cancel-id",
        side="SELL",
        type="STOP_LOSS",
        timeInForce="GTC",
        status="CANCELED",
        origQty=".08",
        executedQty="0",
        cummulativeQuoteQty="0",
        price="0",
        stopPrice="95",
    )
    with pytest.raises(SpotUnavailable):
        check_exchange_order(intent, canceled, ())
    check_exchange_order(intent, canceled, (), exchange_id=12)


def test_protection_checks_full_position_against_market_lot_cap():
    now = datetime.now(UTC)
    rules = SpotRules(
        symbol="ETHUSDT",
        observed_at=now,
        trading=True,
        order_types=("LIMIT", "MARKET", "STOP_LOSS"),
        base_precision=2,
        quote_precision=2,
        price=Lot(minimum=D(".01"), maximum=D(1000), step=D(".01")),
        quantity=Lot(minimum=D(".01"), maximum=D(10), step=D(".01")),
        market_quantity=Lot(minimum=D(".01"), maximum=D(1), step=D(".01")),
        notionals=(Notional(minimum=D(1), minutes=0),),
    )
    book = BookSnapshot(
        sequence=1,
        observed_at=now,
        bids=((D(100), D(100)),),
        asks=((D("100.01"), D(100)),),
        bid_depth=D(10000),
        ask_depth=D(10000),
        spread_bps=D(1),
    )
    market = LiveMarket("ETH", book, rules, D(100), None, None)
    assert market.stop_quantity(D("1.009"), D(90), now) == D(1)
    assert market.stop_quantity(D("1.01"), D(90), now) is None
    assert market.stop_quantity(D(2), D(90), now) is None


@pytest.mark.parametrize("scope", ["symbol", "exchange"])
@pytest.mark.parametrize(
    "limit",
    [
        {},
        {"maxNumAlgoOrders": None},
        {"maxNumAlgoOrders": -1},
        {"maxNumAlgoOrders": 2**63},
        {"maxNumAlgoOrders": True},
        {"maxNumAlgoOrders": "5"},
        {"maxNumAlgoOrders": D("5.5")},
    ],
    ids=["missing", "null", "negative", "overflow", "boolean", "string", "fraction"],
)
async def test_market_evidence_rejects_malformed_algo_order_limits(scope, limit):
    symbol = "ETHUSDT"
    now = datetime.now(UTC)
    filters = [
        {
            "filterType": "PRICE_FILTER",
            "minPrice": "0.01",
            "maxPrice": "1000",
            "tickSize": "0.01",
        },
        {
            "filterType": "LOT_SIZE",
            "minQty": "0.01",
            "maxQty": "10",
            "stepSize": "0.01",
        },
        {
            "filterType": "MIN_NOTIONAL",
            "minNotional": "1",
            "applyToMarket": True,
            "avgPriceMins": 0,
        },
    ]
    exchange_filters = ()
    if scope == "symbol":
        filters.append({"filterType": "MAX_NUM_ALGO_ORDERS", **limit})
    else:
        exchange_filters = ({"filterType": "EXCHANGE_MAX_NUM_ALGO_ORDERS", **limit},)
    information = {
        "symbol": symbol,
        "status": "TRADING",
        "isSpotTradingAllowed": True,
        "baseAsset": "ETH",
        "quoteAsset": "USDT",
        "orderTypes": ["LIMIT", "MARKET", "STOP_LOSS"],
        "baseAssetPrecision": 2,
        "quoteAssetPrecision": 2,
        "filters": filters,
    }
    client = AsyncMock(spec=SpotClient)
    client.exchange_info.return_value = (information, exchange_filters)
    client.depth.return_value = {
        "lastUpdateId": 1,
        "bids": [["100", "100"]],
        "asks": [["100.01", "100"]],
    }
    client.last_trade.return_value = (D(100), now)
    client.average.return_value = (5, D(100), now)
    client.asset_limits.return_value = {}
    client.reference.return_value = None

    with pytest.raises(SpotUnavailable):
        await market_evidence(client, symbol)


@pytest.mark.parametrize("method", ["POST", "DELETE"])
async def test_order_mutation_is_not_replayed_after_connection_drop(
    monkeypatch, method
):
    quote_connections = []
    mutation_connections = []

    async def quote(request):
        quote_connections.append(request.transport)
        return web.json_response(
            {
                "symbol": "ETHUSDT",
                "bidPrice": "100",
                "askPrice": "101",
                "bidQty": "1",
                "askQty": "1",
            }
        )

    async def mutate(request):
        await request.read()
        mutation_connections.append(request.transport)
        if len(mutation_connections) == 1:
            request.transport.abort()
        return web.json_response({}, status=500)

    app = web.Application()
    app.router.add_get("/api/v3/ticker/bookTicker", quote)
    app.router.add_route(method, "/api/v3/order", mutate)
    async with TestServer(app, host="127.0.0.1") as server:
        monkeypatch.setitem(
            binance_spot.HOSTS, "testnet", str(server.make_url("/").origin())
        )

        async with SpotClient(
            "testnet", SecretStr("fixture"), SecretStr("fixture")
        ) as client:
            await client.book("ETHUSDT")
            with pytest.raises(SpotUnavailable):
                if method == "DELETE":
                    await client.cancel("ETHUSDT", 23)
                else:
                    await client.submit("ETHUSDT", "ye-fixture", "SELL", "MARKET", D(1))

    assert len(mutation_connections) == 1
    assert mutation_connections[0] is quote_connections[0]


@pytest.mark.parametrize(
    "http_status, message, kind, exception, retryable",
    [
        (400, "Market is closed.", "LIMIT", SpotRejected, False),
        (400, "Market is closed.", "STOP_LOSS", SpotRejected, True),
        (
            400,
            "Account has insufficient balance for requested action.",
            "STOP_LOSS",
            SpotRejected,
            True,
        ),
        (
            400,
            "This symbol is not permitted for this account.",
            "STOP_LOSS",
            SpotRejected,
            False,
        ),
        (400, "Duplicate order sent.", "STOP_LOSS", SpotUnavailable, None),
        (500, "Market is closed.", "STOP_LOSS", SpotUnavailable, None),
    ],
)
async def test_signed_submission_uses_testnet_and_classifies_only_known_rejects(
    http_status, message, kind, exception, retryable
):
    class Session:
        def request(self, method, url, *, data, headers, allow_redirects):
            assert method == "POST"
            assert str(url) == "https://testnet.binance.vision/api/v3/order"
            assert not allow_redirects
            assert headers["X-MBX-APIKEY"] == "fixturetestkey"
            payload, signature = data.rsplit("&signature=", 1)
            assert parse_qs(payload)["quantity"] == ["0.012345678901234567"]
            assert (
                hmac.digest(b"fixturetestsecret", payload.encode(), "sha256").hex()
                == signature
            )
            return SpotResponseFixture({"code": -2010, "msg": message}, http_status)

    client = SpotClient(
        "testnet", SecretStr("fixturetestkey"), SecretStr("fixturetestsecret")
    )
    client._session = Session()
    with pytest.raises(exception) as denied:
        await client.submit(
            "ETHUSDT",
            "ye-fixture",
            "SELL" if kind == "STOP_LOSS" else "BUY",
            kind,
            D("0.012345678901234567"),
            limit=D(100) if kind == "LIMIT" else None,
            stop=D(95) if kind == "STOP_LOSS" else None,
        )
    assert type(denied.value) is exception
    if isinstance(denied.value, SpotRejected):
        assert denied.value.retryable is retryable
