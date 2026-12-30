import asyncio
import json
from threading import Event
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import aiohttp
import pytest
import requests
from app.services import binance_market
from app.services.binance_market import BinanceMarketClient, MarketDataError


def response(payload, *, status=200, headers=None):
    result = requests.Response()
    result.status_code = status
    result.headers.update({"Content-Type": "application/json", **(headers or {})})
    result._content = json.dumps(payload).encode()
    return result


async def test_spot_rest_preserves_the_public_payload(monkeypatch):
    metadata = {
        "symbols": [{"symbol": "BTCUSDT", "permissionSets": [["SPOT"]]}],
        "futureField": ["preserve", "this"],
    }
    candle = [0, "1.0", "2.0", "1.0", "2.0", "3.0", 59_999, "5.0", 2, "1", "2", "0"]
    book = {"lastUpdateId": 17, "bids": [["1.0", "3.0"]], "asks": [["2.0", "4.0"]]}
    trade = {"a": 32, "p": "1.0", "q": "2.0", "f": 32, "l": 32, "T": 4, "m": True}
    expected = {
        "/api/v3/exchangeInfo": ({"permissions": ["SPOT"]}, metadata),
        "/api/v3/klines": (
            {
                "symbol": ["BTCUSDT"],
                "interval": ["1m"],
                "startTime": ["0"],
                "endTime": ["59999"],
                "limit": ["1"],
            },
            [candle],
        ),
        "/api/v3/depth": ({"symbol": ["BTCUSDT"], "limit": ["100"]}, book),
        "/api/v3/aggTrades": (
            {"symbol": ["BTCUSDT"], "fromId": ["32"], "limit": ["1"]},
            [trade],
        ),
    }

    def send(_session, request, **kwargs):
        url = urlsplit(request.url)
        query, payload = expected[url.path]
        assert (url.scheme, url.netloc) == ("https", "data-api.binance.vision")
        assert request.method == "GET"
        assert parse_qs(url.query) == query
        assert "X-MBX-APIKEY" not in request.headers
        assert "Authorization" not in request.headers
        assert kwargs["timeout"] > 0
        return response(payload)

    monkeypatch.setattr(requests.Session, "send", send)
    client = BinanceMarketClient()
    try:
        assert await client.exchange_info() == metadata
        assert await client.candles("btcusdt", "1m", 0, 59_999, 1) == [candle]
        assert await client.depth("BTCUSDT") == book
        assert await client.aggregate_trades("BTCUSDT", 32, 1) == [trade]
    finally:
        await client.close()


@pytest.mark.parametrize("status", [418, 429])
async def test_retry_after_blocks_all_rest_endpoints(monkeypatch, status):
    clock = [7.0]
    requests_sent = []

    def send(_session, request, **kwargs):
        requests_sent.append(request.url)
        if len(requests_sent) == 1:
            return response(
                {"code": -1003}, status=status, headers={"Retry-After": "9"}
            )
        return response({"symbols": []})

    monkeypatch.setattr(binance_market, "monotonic", lambda: clock[0])
    monkeypatch.setattr(requests.Session, "send", send)
    client = BinanceMarketClient()
    try:
        with pytest.raises(MarketDataError) as first:
            await client.depth("BTCUSDT")
        assert first.value.retry_after == 9

        clock[0] += 8
        with pytest.raises(MarketDataError) as blocked:
            await client.exchange_info()
        assert blocked.value.retry_after == 1
        assert len(requests_sent) == 1

        clock[0] += 1
        assert await client.exchange_info() == {"symbols": []}
    finally:
        await client.close()


async def test_ip_weight_from_binance_limits_the_next_call(monkeypatch):
    clock = [42.0]
    requests_sent = []

    def send(_session, request, **kwargs):
        requests_sent.append(request.url)
        return response({"symbols": []}, headers={"x-mbx-used-weight-1m": "4799"})

    monkeypatch.setattr(binance_market, "time", lambda: clock[0])
    monkeypatch.setattr(requests.Session, "send", send)
    client = BinanceMarketClient()
    try:
        await client.exchange_info()
        with pytest.raises(MarketDataError) as blocked:
            await client.exchange_info()
        assert blocked.value.retry_after == 18
        assert len(requests_sent) == 1

        clock[0] += 18
        await client.exchange_info()
        assert len(requests_sent) == 2
    finally:
        await client.close()


async def test_malformed_public_rest_response_fails_closed(monkeypatch):
    monkeypatch.setattr(
        requests.Session, "send", lambda *_args, **_kwargs: response({"symbols": "BTC"})
    )
    client = BinanceMarketClient()
    try:
        with pytest.raises(MarketDataError, match="exchangeInfo"):
            await client.exchange_info()
    finally:
        await client.close()


async def test_cancelling_a_rest_caller_does_not_release_its_in_flight_slot(
    monkeypatch,
):
    loop = asyncio.get_running_loop()
    first_entered = asyncio.Event()
    release = Event()
    requests_sent = []

    def send(_session, request, **_kwargs):
        requests_sent.append(request.url)
        if len(requests_sent) == 1:
            loop.call_soon_threadsafe(first_entered.set)
            assert release.wait(5)
        return response({"symbols": []})

    monkeypatch.setattr(binance_market, "REST_CONCURRENCY", 1)
    monkeypatch.setattr(requests.Session, "send", send)
    client = BinanceMarketClient()
    first = asyncio.create_task(client.exchange_info())
    try:
        await asyncio.wait_for(first_entered.wait(), 3)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first

        with monkeypatch.context() as timeout:
            timeout.setattr(binance_market, "REST_DEADLINE", 0.25)
            with pytest.raises(MarketDataError, match="timed out"):
                await client.exchange_info()
        assert len(requests_sent) == 1
        release.set()
        assert await client.exchange_info() == {"symbols": []}
        assert len(requests_sent) == 2
    finally:
        release.set()
        await client.close()


def ws_message(message_type, data):
    return SimpleNamespace(type=message_type, data=data)


def ws_text(data):
    return ws_message(aiohttp.WSMsgType.TEXT, json.dumps(data))


class Socket:
    def __init__(self, messages):
        self.messages = iter(messages)
        self.opened = 0
        self.closed = False
        self.payloads = []
        self.pongs = []

    async def __aenter__(self):
        self.opened += 1
        return self

    async def __aexit__(self, *_args):
        self.closed = True

    async def send_json(self, payload):
        self.payloads.append(payload)

    async def receive(self):
        message = next(self.messages, None)
        if message is None:
            await asyncio.Future()
        return message

    async def pong(self, payload):
        self.pongs.append(payload)


def patch_socket(monkeypatch, socket):
    def connect(_session, url, **kwargs):
        assert url == "wss://data-stream.binance.vision:443/stream"
        assert kwargs["autoping"] is False
        return socket

    monkeypatch.setattr(aiohttp.ClientSession, "ws_connect", connect)


@pytest.mark.parametrize(
    "disconnect",
    [
        ws_message(aiohttp.WSMsgType.CLOSE, 1000),
        ws_text({"stream": "!serverShutdown", "data": {"e": "serverShutdown"}}),
    ],
)
async def test_market_stream_echoes_ping_and_surfaces_disconnect(
    monkeypatch, disconnect
):
    ticker = {"e": "24hrTicker", "s": "BTCUSDT", "E": 59_999, "c": "2.0"}
    candle = {"e": "kline", "s": "BTCUSDT", "k": {"i": "1m", "x": False}}
    closed_candle = {"e": "kline", "s": "BTCUSDT", "k": {"i": "1m", "x": True}}
    trade = {"e": "aggTrade", "s": "BTCUSDT", "E": 60_110, "a": 3184}
    depth = {"e": "depthUpdate", "s": "BTCUSDT", "U": 570, "u": 581, "b": [], "a": []}
    socket = Socket(
        [
            ws_text({"result": None, "id": 1}),
            ws_message(aiohttp.WSMsgType.PING, b"echo this"),
            ws_text({"stream": "btcusdt@ticker", "data": ticker}),
            ws_text({"stream": "btcusdt@kline_1m", "data": candle}),
            ws_text({"stream": "btcusdt@kline_1m", "data": closed_candle}),
            ws_text({"stream": "btcusdt@aggTrade", "data": trade}),
            ws_text({"stream": "btcusdt@depth", "data": depth}),
            disconnect,
        ]
    )
    patch_socket(monkeypatch, socket)

    client = BinanceMarketClient()
    try:
        stream = client.stream(["BTCUSDT", "btcusdt"])
        assert await anext(stream) == ticker
        assert await anext(stream) == candle
        assert await anext(stream) == closed_candle
        assert await anext(stream) == trade
        assert await anext(stream) == depth
        with pytest.raises(MarketDataError):
            await asyncio.wait_for(anext(stream), 1)
    finally:
        await client.close()

    assert socket.opened == 1
    assert socket.closed
    assert socket.pongs == [b"echo this"]
    [subscription] = socket.payloads
    assert subscription["method"] == "SUBSCRIBE"
    assert set(subscription["params"]) == {
        "btcusdt@ticker",
        "btcusdt@aggTrade",
        "btcusdt@depth",
        "btcusdt@referencePrice",
        "btcusdt@kline_1m",
        "btcusdt@kline_5m",
        "btcusdt@kline_15m",
        "btcusdt@kline_1h",
        "btcusdt@kline_4h",
    }


async def test_market_stream_expiring_heartbeat_terminates_a_quiet_socket(monkeypatch):
    monkeypatch.setattr(binance_market, "WS_PING_TIMEOUT", 0.01)
    socket = Socket([ws_text({"result": None, "id": 1})])
    patch_socket(monkeypatch, socket)
    client = BinanceMarketClient()
    try:
        with pytest.raises(MarketDataError, match="heartbeat"):
            await asyncio.wait_for(anext(client.stream(["BTCUSDT"])), 1)
    finally:
        await client.close()
    assert socket.closed


async def test_cancelled_stream_closes_the_socket(monkeypatch):
    socket = Socket([ws_text({"result": None, "id": 1})])
    patch_socket(monkeypatch, socket)
    client = BinanceMarketClient()
    stream = client.stream(["BTCUSDT"])
    pending = asyncio.create_task(anext(stream))
    try:
        await asyncio.sleep(0)
        assert socket.opened == 1
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert socket.closed
    finally:
        await client.close()
