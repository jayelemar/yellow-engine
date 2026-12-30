import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack
from operator import itemgetter
from time import monotonic, time
from typing import Any

import aiohttp
from binance_common.configuration import ConfigurationRestAPI
from binance_common.errors import Error as BinanceError
from binance_common.errors import RateLimitBanError, TooManyRequestsError
from binance_common.models import ApiResponse
from binance_sdk_spot.rest_api import SpotRestAPI

REST_URL = "https://data-api.binance.vision"
WS_URL = "wss://data-stream.binance.vision:443/stream"
REST_CONCURRENCY = 4
REST_TIMEOUT = 6
REST_DEADLINE = 15
REST_MINUTE_WEIGHT = 4_800
WS_CONNECT_TIMEOUT = 10
WS_SUBSCRIBE_TIMEOUT = 10
WS_PING_TIMEOUT = 60
WS_PONG_TIMEOUT = 5
WS_ROTATION = 23 * 60 * 60 + 55 * 60
WS_MAX_STREAMS = 1_024
WS_MAX_MESSAGE_BYTES = 1024 * 1024
WS_SUBSCRIPTION_ID = 1

STREAM_EVENTS = {
    "ticker": "24hrTicker",
    "aggTrade": "aggTrade",
    "depth": "depthUpdate",
    "referencePrice": "referencePrice",
    "kline_1m": "kline",
    "kline_5m": "kline",
    "kline_15m": "kline",
    "kline_1h": "kline",
    "kline_4h": "kline",
}
KLINE_INTERVALS = frozenset(
    "1s 1m 3m 5m 15m 30m 1h 2h 4h 6h 8h 12h 1d 3d 1w 1M".split()
)
DEPTH_WEIGHTS = ((100, 5), (500, 25), (1_000, 50), (5_000, 250), (7_500, 500))

type JsonObject = dict[str, Any]


class MarketDataError(RuntimeError):
    """A public market-data operation failed or returned an invalid response."""

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class _PublicSpotRestAPI(SpotRestAPI):
    def __init__(self) -> None:
        configuration = ConfigurationRestAPI(
            base_path=REST_URL, timeout=REST_TIMEOUT * 1_000, retries=0
        )
        configuration.base_headers.pop("X-MBX-APIKEY", None)
        super().__init__(configuration)
        # The SDK owns its requests session. Suppress ambient netrc/proxy auth and
        # intercept redirects before requests can leave the market-data-only host.
        self._session.trust_env = False
        self._session.hooks["response"].append(self._reject_redirect)

    @staticmethod
    def _reject_redirect(response: Any, **_kwargs: Any) -> None:
        if 300 <= response.status_code < 400:
            response.close()
            raise MarketDataError("Binance public REST endpoint redirected")

    def close(self) -> None:
        self._session.close()


async def _reject_ws_redirect(
    _session: aiohttp.ClientSession,
    _context: Any,
    _params: aiohttp.TraceRequestRedirectParams,
) -> None:
    raise MarketDataError("Binance public market stream redirected")


def _symbol(symbol: str) -> str:
    if not symbol.isalnum():
        raise MarketDataError("Invalid Binance symbol")
    return symbol.upper()


def _limit(limit: int, maximum: int) -> None:
    if not 1 <= limit <= maximum:
        raise MarketDataError("Invalid Binance request limit")


class BinanceMarketClient:
    """Public Binance Spot REST reads and one connection per stream iteration."""

    def __init__(self) -> None:
        self._closed = False
        self._rest_clients = [_PublicSpotRestAPI() for _ in range(REST_CONCURRENCY)]
        self._rest_pool: asyncio.Queue[_PublicSpotRestAPI] = asyncio.Queue()
        for client in self._rest_clients:
            self._rest_pool.put_nowait(client)
        self._rest_tasks: set[asyncio.Task[ApiResponse[Any]]] = set()
        self._ws_sessions: set[aiohttp.ClientSession] = set()
        self._rest_blocked_until = 0.0
        self._ws_blocked_until = 0.0
        self._weight_budget = REST_MINUTE_WEIGHT
        self._weight_minute = -1
        self._weight_used = 0

    async def exchange_info(self) -> JsonObject:
        data = await self._get("exchangeInfo", 20, permissions="SPOT")
        symbols = data.get("symbols") if isinstance(data, dict) else None
        if not isinstance(symbols, list) or not all(
            isinstance(s, dict) for s in symbols
        ):
            raise MarketDataError("Invalid Binance exchangeInfo response")

        limits = data.get("rateLimits")
        if isinstance(limits, list):
            for limit in limits:
                if (
                    isinstance(limit, dict)
                    and limit.get("rateLimitType") == "REQUEST_WEIGHT"
                    and limit.get("interval") == "MINUTE"
                    and limit.get("intervalNum") == 1
                    and type(limit.get("limit")) is int
                    and limit["limit"] > 0
                ):
                    self._weight_budget = min(
                        REST_MINUTE_WEIGHT, limit["limit"] * 4 // 5
                    )
        return data

    async def candles(
        self, symbol: str, interval: str, start_ms: int, end_ms: int, limit: int = 500
    ) -> list[list[Any]]:
        """Read UTC klines with the exchange's inclusive millisecond bounds."""
        _limit(limit, 1_000)
        if interval not in KLINE_INTERVALS or not 0 <= start_ms <= end_ms:
            raise MarketDataError("Invalid Binance kline interval or time bounds")
        data = await self._get(
            "klines",
            2,
            symbol=_symbol(symbol),
            interval=interval,
            startTime=start_ms,
            endTime=end_ms,
            limit=limit,
        )
        if not isinstance(data, list) or not all(
            isinstance(row, list) and len(row) == 12 for row in data
        ):
            raise MarketDataError("Invalid Binance klines response")
        return data

    async def depth(self, symbol: str, limit: int = 100) -> JsonObject:
        _limit(limit, DEPTH_WEIGHTS[-1][0])
        weight = next(weight for upper, weight in DEPTH_WEIGHTS if limit <= upper)
        data = await self._get("depth", weight, symbol=_symbol(symbol), limit=limit)
        if (
            not isinstance(data, dict)
            or type(data.get("lastUpdateId")) is not int
            or not isinstance(data.get("bids"), list)
            or not isinstance(data.get("asks"), list)
        ):
            raise MarketDataError("Invalid Binance depth response")
        return data

    async def average_price(self, symbol: str) -> JsonObject:
        data = await self._get("avgPrice", 2, symbol=_symbol(symbol))
        if not isinstance(data, dict):
            raise MarketDataError("Invalid Binance average price response")
        return data

    async def aggregate_trades(
        self, symbol: str, from_id: int, limit: int = 500
    ) -> list[JsonObject]:
        """Read aggregate trades beginning at the supplied inclusive trade ID."""
        _limit(limit, 1_000)
        if from_id < 0:
            raise MarketDataError("Invalid Binance aggregate trade ID")
        data = await self._get(
            "aggTrades", 4, symbol=_symbol(symbol), fromId=from_id, limit=limit
        )
        if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
            raise MarketDataError("Invalid Binance aggTrades response")
        return data

    async def _get(self, endpoint: str, weight: int, **query: str | int) -> Any:
        try:
            async with asyncio.timeout(REST_DEADLINE):
                rest = await self._rest_pool.get()
                try:
                    self._reserve_weight(weight)
                except MarketDataError:
                    self._rest_pool.put_nowait(rest)
                    raise

                request = asyncio.create_task(self._fetch(rest, endpoint, query))
                self._rest_tasks.add(request)
                request.add_done_callback(self._finish_request)
                # Hold the slot until the SDK thread exits, even if its caller
                # times out or is cancelled while the socket is being read.
                response = await asyncio.shield(request)
                return response.data()
        except TimeoutError as error:
            raise MarketDataError(f"Binance {endpoint} request timed out") from error

    def _check_open(self) -> None:
        if self._closed:
            raise MarketDataError("Binance market-data client is closed")

    def _roll_weight_window(self) -> float:
        now = time()
        minute = int(now // 60)
        if minute != self._weight_minute:
            self._weight_minute = minute
            self._weight_used = 0
        return (minute + 1) * 60 - now

    def _reserve_weight(self, weight: int) -> None:
        self._check_open()
        blocked_for = self._rest_blocked_until - monotonic()
        if blocked_for > 0:
            raise MarketDataError(
                "Binance REST is rate limited", retry_after=blocked_for
            )

        until_reset = self._roll_weight_window()
        if self._weight_used + weight > self._weight_budget:
            raise MarketDataError(
                "Binance REST request budget exhausted", retry_after=until_reset
            )
        self._weight_used += weight

    async def _fetch(
        self, rest: _PublicSpotRestAPI, endpoint: str, query: dict[str, str | int]
    ) -> ApiResponse[Any]:
        try:
            # The SDK's unsigned request API preserves the exchange's JSON keys
            # and additional fields without coercing them into generated models.
            response = await asyncio.to_thread(
                rest.send_request, f"/api/v3/{endpoint}", "GET", query
            )
            self._roll_weight_window()
            for limit in response.rate_limits:
                if (
                    limit.rateLimitType == "REQUEST_WEIGHT"
                    and limit.interval == "MINUTE"
                    and limit.intervalNum == 1
                ):
                    self._weight_used = max(self._weight_used, limit.count)
            return response
        except (RateLimitBanError, TooManyRequestsError) as error:
            seconds = error.retry_after
            if seconds is None or seconds < 0:
                seconds = 120 if isinstance(error, RateLimitBanError) else 60
            self._rest_blocked_until = max(
                self._rest_blocked_until, monotonic() + max(1, seconds)
            )
            raise MarketDataError(
                "Binance REST is rate limited",
                retry_after=self._rest_blocked_until - monotonic(),
            ) from error
        except (BinanceError, ValueError) as error:
            raise MarketDataError(f"Binance {endpoint} request failed") from error
        finally:
            self._rest_pool.put_nowait(rest)

    def _finish_request(self, request: asyncio.Task[ApiResponse[Any]]) -> None:
        self._rest_tasks.discard(request)
        if not request.cancelled():
            request.exception()

    async def stream(self, symbols: Sequence[str]) -> AsyncIterator[JsonObject]:
        """Yield unwrapped events from one Spot connection generation."""
        self._check_open()
        subscriptions = {
            f"{_symbol(symbol).lower()}@{topic}": event
            for symbol in set(symbols)
            for topic, event in STREAM_EVENTS.items()
        }
        if not subscriptions:
            return
        if len(subscriptions) > WS_MAX_STREAMS:
            raise MarketDataError("Binance market stream subscription limit exceeded")

        blocked_for = self._ws_blocked_until - monotonic()
        if blocked_for > 0:
            raise MarketDataError(
                "Binance stream is rate limited", retry_after=blocked_for
            )

        redirect_guard = aiohttp.TraceConfig()
        redirect_guard.on_request_redirect.append(_reject_ws_redirect)
        # The SDK can replace a connection internally. The worker needs every
        # disconnect to end this iterator before it starts a new generation.
        async with (
            aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=None),
                cookie_jar=aiohttp.DummyCookieJar(),
                trace_configs=[redirect_guard],
                trust_env=False,
            ) as session,
            AsyncExitStack() as stack,
        ):
            self._ws_sessions.add(session)
            try:
                async with asyncio.timeout(WS_CONNECT_TIMEOUT):
                    socket = await stack.enter_async_context(
                        session.ws_connect(
                            WS_URL,
                            autoping=False,
                            timeout=aiohttp.ClientWSTimeout(ws_close=2),
                            max_msg_size=WS_MAX_MESSAGE_BYTES,
                        )
                    )
                    await socket.send_json(
                        {
                            "method": "SUBSCRIBE",
                            "params": sorted(subscriptions),
                            "id": WS_SUBSCRIPTION_ID,
                        }
                    )
                async for event in self._events(socket, subscriptions):
                    yield event
            except aiohttp.WSServerHandshakeError as error:
                if error.status not in (418, 429):
                    raise MarketDataError(
                        "Binance market stream handshake failed"
                    ) from error
                header = error.headers.get("Retry-After", "") if error.headers else ""
                seconds = max(1, int(header)) if header.isdecimal() else 60
                self._ws_blocked_until = max(
                    self._ws_blocked_until, monotonic() + seconds
                )
                raise MarketDataError(
                    "Binance stream is rate limited", retry_after=seconds
                ) from error
            except (aiohttp.ClientError, OSError) as error:
                raise MarketDataError("Binance market stream disconnected") from error
            finally:
                self._ws_sessions.discard(session)

    @staticmethod
    async def _events(
        socket: aiohttp.ClientWebSocketResponse, subscriptions: dict[str, str]
    ) -> AsyncIterator[JsonObject]:
        clock = asyncio.get_running_loop().time
        opened = clock()
        ping_by = opened + WS_PING_TIMEOUT
        subscribe_by = opened + WS_SUBSCRIBE_TIMEOUT
        rotate_by = opened + WS_ROTATION
        while True:
            deadline, reason = min(
                (ping_by, "heartbeat expired"),
                (subscribe_by, "subscription timed out"),
                (rotate_by, "scheduled rotation"),
                key=itemgetter(0),
            )
            try:
                if clock() >= deadline:
                    raise TimeoutError
                async with asyncio.timeout_at(deadline):
                    message = await socket.receive()
            except TimeoutError as error:
                raise MarketDataError(f"Binance market stream {reason}") from error

            if message.type == aiohttp.WSMsgType.PING:
                ping_by = clock() + WS_PING_TIMEOUT
                async with asyncio.timeout(WS_PONG_TIMEOUT):
                    await socket.pong(message.data)
                continue
            if message.type == aiohttp.WSMsgType.PONG:
                continue
            if message.type != aiohttp.WSMsgType.TEXT:
                raise MarketDataError("Binance market stream disconnected")

            try:
                payload = json.loads(message.data)
            except ValueError as error:
                raise MarketDataError("Invalid Binance market stream JSON") from error
            if not isinstance(payload, dict):
                raise MarketDataError("Invalid Binance market stream response")
            if payload == {"id": WS_SUBSCRIPTION_ID, "result": None}:
                subscribe_by = float("inf")
                continue
            event = payload.get("data", payload)
            if isinstance(event, dict) and event.get("e") == "serverShutdown":
                raise MarketDataError("Binance market stream server shutdown")
            topic = payload.get("stream")
            if (
                not isinstance(event, dict)
                or not isinstance(topic, str)
                or topic not in subscriptions
                or event.get("e") != subscriptions[topic]
            ):
                raise MarketDataError("Invalid Binance market stream event")
            yield event

    async def close(self) -> None:
        self._closed = True
        await asyncio.gather(
            *(session.close() for session in self._ws_sessions),
            *self._rest_tasks,
            return_exceptions=True,
        )
        for client in self._rest_clients:
            client.close()
