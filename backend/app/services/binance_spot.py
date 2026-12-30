"""Signed Spot transport. Mutations have one attempt and explicit readback."""

import hmac
import json
import re
from datetime import UTC, datetime
from decimal import Decimal
from time import time_ns
from types import TracebackType
from typing import Annotated, Literal, Self, TypeVar
from urllib.parse import urlencode

import aiohttp
from app.core.config import Settings
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    TypeAdapter,
    ValidationError,
)
from yarl import URL

Target = Literal["testnet", "production"]
HOSTS: dict[Target, str] = {
    "testnet": "https://testnet.binance.vision",
    "production": "https://api.binance.com",
}
SYMBOL = re.compile(r"[A-Z0-9]{1,32}")
CREDENTIAL = re.compile(r"[A-Za-z0-9]{1,128}")
EXCHANGE_TERMINAL = frozenset(
    {"FILLED", "CANCELED", "REJECTED", "EXPIRED", "EXPIRED_IN_MATCH"}
)
TERMINAL = EXCHANGE_TERMINAL | {"RETRYABLE_REJECT", "ABSENT", "UNSENT"}
ACTIVE = frozenset({"NEW", "PARTIALLY_FILLED", "PENDING_CANCEL", "PENDING_NEW"})
DEFINITE_REJECTIONS = frozenset({-1013, -1021, -1022, -2014, -2015})
STOP_RETRY_REJECTIONS = frozenset(
    {
        "Market is closed.",
        "Account has insufficient balance for requested action.",
    }
)
VENUE_REJECTIONS = STOP_RETRY_REJECTIONS | {
    "Market orders are not supported for this symbol.",
    "Order would trigger immediately.",
    "This symbol is not permitted for this account.",
}
FILL_PAGE_LIMIT = 1000
MAX_FILL_PAGES = 10


class SpotUnavailable(Exception):
    """Transport, account, or response state could not be verified."""


class SpotRejected(SpotUnavailable):
    """Binance definitively rejected this submission without executing it."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


class SpotMissing(SpotUnavailable):
    """A specific order was not visible to a status query."""


class SpotRateLimited(SpotUnavailable):
    def __init__(self, seconds: int) -> None:
        super().__init__("Spot request rate limited")
        self.seconds = seconds


async def _single_attempt_mutations(
    request: aiohttp.ClientRequest, handler: aiohttp.ClientHandlerType
) -> aiohttp.ClientResponse:
    try:
        return await handler(request)
    except (aiohttp.ClientOSError, aiohttp.ServerDisconnectedError):
        if request.method == "GET":
            raise
        # Classify uncertain mutations before aiohttp's connection retry loop.
        raise SpotUnavailable("Spot order response could not be verified") from None


class SpotResponse(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore", hide_input_in_errors=True)


Amount = Annotated[Decimal, Field(ge=0, max_digits=38, decimal_places=18)]
Positive = Annotated[Decimal, Field(gt=0, max_digits=38, decimal_places=18)]
Identity = Annotated[int, Field(ge=0, strict=True)]
AssetName = Annotated[str, Field(pattern=r"^[\p{L}\p{N}\p{M}]{1,32}$")]


class Balance(SpotResponse):
    asset: AssetName
    free: Amount
    locked: Amount

    @property
    def total(self) -> Decimal:
        return self.free + self.locked


class SpotAccount(SpotResponse):
    uid: Identity
    can_trade: Annotated[bool, Field(alias="canTrade", strict=True)]
    account_type: Literal["SPOT"] = Field(alias="accountType")
    balances: tuple[Balance, ...]

    def balance(self, asset: str) -> Balance:
        return next(
            (item for item in self.balances if item.asset == asset),
            Balance(asset=asset, free=Decimal(0), locked=Decimal(0)),
        )


class KeyPermissions(SpotResponse):
    spot: Annotated[bool, Field(alias="enableSpotAndMarginTrading", strict=True)]
    read: Annotated[bool, Field(alias="enableReading", strict=True)]
    withdrawals: Annotated[bool, Field(alias="enableWithdrawals", strict=True)]
    futures: Annotated[bool, Field(alias="enableFutures", strict=True)]
    margin: Annotated[bool, Field(alias="enableMargin", strict=True)]
    transfer: Annotated[bool, Field(alias="permitsUniversalTransfer", strict=True)]
    internal: Annotated[bool, Field(alias="enableInternalTransfer", strict=True)]


class SpotOrder(SpotResponse):
    symbol: str
    exchange_id: Identity = Field(alias="orderId")
    client_id: str = Field(alias="clientOrderId")
    side: Literal["BUY", "SELL"]
    kind: str = Field(alias="type")
    time_in_force: str = Field(alias="timeInForce")
    status: str
    quantity: Positive = Field(alias="origQty")
    executed: Amount = Field(alias="executedQty")
    quote: Amount = Field(alias="cummulativeQuoteQty")
    price: Amount
    stop: Amount = Field(alias="stopPrice")


class SpotFill(SpotResponse):
    symbol: str
    exchange_id: Identity = Field(alias="id")
    order_id: Identity = Field(alias="orderId")
    buyer: Annotated[bool, Field(alias="isBuyer", strict=True)]
    quantity: Positive = Field(alias="qty")
    price: Positive
    quote: Positive = Field(alias="quoteQty")
    fee: Amount = Field(alias="commission")
    fee_asset: Annotated[
        str, Field(alias="commissionAsset", pattern=r"^[A-Z0-9]{1,20}$")
    ]
    executed_ms: Identity = Field(alias="time")


class SpotSymbolAssets(SpotResponse):
    symbol: AssetName
    base: AssetName = Field(alias="baseAsset")
    quote: AssetName = Field(alias="quoteAsset")


class SpotSymbolAssetsResponse(SpotResponse):
    symbols: tuple[SpotSymbolAssets, ...]


class Book(SpotResponse):
    symbol: str
    bid: Positive = Field(alias="bidPrice")
    ask: Positive = Field(alias="askPrice")
    bid_quantity: Positive = Field(alias="bidQty")
    ask_quantity: Positive = Field(alias="askQty")


class Commission(SpotResponse):
    maker: Amount
    taker: Amount
    buyer: Amount
    seller: Amount


class Commissions(SpotResponse):
    symbol: str
    standard: Commission = Field(alias="standardCommission")
    special: Commission = Field(alias="specialCommission")
    tax: Commission = Field(alias="taxCommission")

    def bps(self, side: Literal["buyer", "seller"]) -> Decimal:
        return (
            sum(
                (
                    max(rate.maker, rate.taker) + getattr(rate, side)
                    for rate in (self.standard, self.special, self.tax)
                ),
                Decimal(0),
            )
            * 10000
        )


Shape = TypeVar("Shape")


class SpotClient:
    def __init__(self, target: Target, key: SecretStr, secret: SecretStr) -> None:
        self.target = target
        self._key = key
        self._secret = secret
        self._session: aiohttp.ClientSession | None = None

    @classmethod
    def configured(cls, settings: Settings) -> Self | None:
        target = settings.binance_spot_target
        if target == "disabled" or (
            target == "production" and settings.app_env == "testing"
        ):
            return None
        if target == "testnet":
            key, secret = (
                settings.binance_testnet_api_key,
                settings.binance_testnet_api_secret,
            )
        else:
            key, secret = (
                settings.binance_spot_api_key,
                settings.binance_spot_api_secret,
            )
        if (
            not key
            or not secret
            or not all(
                CREDENTIAL.fullmatch(item.get_secret_value()) for item in (key, secret)
            )
        ):
            return None
        return cls(target, key, secret)

    async def __aenter__(self) -> Self:
        self._session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=8, connect=3),
            trust_env=False,
            middlewares=(_single_attempt_mutations,),
        )
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self._session:
            await self._session.close()
            self._session = None

    async def _request(
        self,
        method: Literal["GET", "POST", "DELETE"],
        path: str,
        params: dict[str, str | int],
        shape: type[Shape],
        *,
        signed: bool = False,
        looking_up_order: bool = False,
        looking_up_reference: bool = False,
    ) -> Shape:
        if self._session is None:
            raise SpotUnavailable("Spot client is closed")
        headers = {}
        body = urlencode(params)
        if signed:
            body = urlencode(
                {**params, "timestamp": time_ns() // 1_000_000, "recvWindow": 5000}
            )
            signature = hmac.digest(
                self._secret.get_secret_value().encode(), body.encode(), "sha256"
            ).hex()
            body += f"&signature={signature}"
            headers["X-MBX-APIKEY"] = self._key.get_secret_value()
        url = HOSTS[self.target] + path
        if method == "POST":
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif body:
            url += f"?{body}"
        try:
            async with self._session.request(
                method,
                URL(url, encoded=True),
                data=body if method == "POST" else None,
                headers=headers,
                allow_redirects=False,
            ) as response:
                if response.status in {418, 429}:
                    retry = response.headers.get("Retry-After", "")
                    delay = (
                        int(retry)
                        if retry.isascii() and retry.isdigit() and len(retry) <= 7
                        else 60
                    )
                    raise SpotRateLimited(max(1, delay))
                result = await response.json(
                    loads=lambda raw: json.loads(raw, parse_float=Decimal)
                )
                if response.status != 200:
                    code = result.get("code") if isinstance(result, dict) else None
                    if looking_up_order and code == -2013 and response.status == 400:
                        raise SpotMissing("Order not visible")
                    if (
                        looking_up_reference
                        and code == -2043
                        and response.status == 400
                    ):
                        return TypeAdapter(shape).validate_python(
                            {"symbol": params["symbol"], "referencePrice": None}
                        )
                    message = result.get("msg") if isinstance(result, dict) else None
                    known_order_reject = (
                        code == -2010
                        and isinstance(message, str)
                        and message in VENUE_REJECTIONS
                    )
                    if (
                        400 <= response.status < 500
                        and response.status != 409
                        and type(code) is int
                        and (code in DEFINITE_REJECTIONS or known_order_reject)
                    ):
                        raise SpotRejected(
                            "Spot request rejected",
                            retryable=code in {-1013, -1021}
                            or message == "Order would trigger immediately."
                            or (
                                known_order_reject
                                and method == "POST"
                                and path == "/api/v3/order"
                                and params.get("type") == "STOP_LOSS"
                                and message in STOP_RETRY_REJECTIONS
                            ),
                        )
                    raise SpotUnavailable("Spot response could not be verified")
                return TypeAdapter(shape).validate_python(result)
        except (aiohttp.ClientError, TimeoutError, ValueError, ValidationError):
            raise SpotUnavailable("Spot response could not be verified") from None

    async def account(self) -> SpotAccount:
        account = await self._request(
            "GET", "/api/v3/account", {}, SpotAccount, signed=True
        )
        if len({balance.asset for balance in account.balances}) != len(
            account.balances
        ):
            raise SpotUnavailable("Spot balances could not be verified")
        return account

    async def verify_permissions(self) -> None:
        if self.target == "testnet":
            return
        permissions = await self._request(
            "GET", "/sapi/v1/account/apiRestrictions", {}, KeyPermissions, signed=True
        )
        if not (permissions.spot and permissions.read) or any(
            (
                permissions.withdrawals,
                permissions.futures,
                permissions.margin,
                permissions.transfer,
                permissions.internal,
            )
        ):
            raise SpotUnavailable("Spot key permissions could not be verified")

    async def open_orders(self) -> tuple[SpotOrder, ...]:
        return await self._request(
            "GET", "/api/v3/openOrders", {}, tuple[SpotOrder, ...], signed=True
        )

    async def order(
        self, symbol: str, client_id: str | None = None, exchange_id: int | None = None
    ) -> SpotOrder:
        lookup: dict[str, str | int] = {"symbol": symbol}
        if exchange_id is not None:
            if type(exchange_id) is not int or exchange_id < 0:
                raise SpotUnavailable("Spot order ID could not be verified")
            lookup["orderId"] = exchange_id
        elif client_id:
            lookup["origClientOrderId"] = client_id
        else:
            raise SpotUnavailable("Spot order ID could not be verified")
        order = await self._request(
            "GET",
            "/api/v3/order",
            lookup,
            SpotOrder,
            signed=True,
            looking_up_order=True,
        )
        if order.symbol != symbol or (
            exchange_id is not None and order.exchange_id != exchange_id
        ):
            raise SpotUnavailable("Spot order identity could not be verified")
        return order

    async def fills(self, symbol: str, exchange_id: int) -> tuple[SpotFill, ...]:
        return await self._fills_from(symbol, 0, exchange_id=exchange_id)

    async def fills_since(self, symbol: str, trade_id: int) -> tuple[SpotFill, ...]:
        return await self._fills_from(symbol, trade_id)

    async def _fills_from(
        self, symbol: str, from_id: int, *, exchange_id: int | None = None
    ) -> tuple[SpotFill, ...]:
        fills: list[SpotFill] = []
        params: dict[str, str | int] = {"symbol": symbol, "limit": FILL_PAGE_LIMIT}
        if exchange_id is not None:
            params["orderId"] = exchange_id
        for _ in range(MAX_FILL_PAGES):
            page = await self._request(
                "GET",
                "/api/v3/myTrades",
                {**params, "fromId": from_id},
                tuple[SpotFill, ...],
                signed=True,
            )
            if len(page) > FILL_PAGE_LIMIT:
                raise SpotUnavailable("Spot fill page exceeds the requested limit")
            for fill in page:
                if (
                    fill.symbol != symbol
                    or (exchange_id is not None and fill.order_id != exchange_id)
                    or fill.exchange_id < from_id
                ):
                    raise SpotUnavailable("Spot fill page could not be verified")
                from_id = fill.exchange_id + 1
            fills.extend(page)
            if len(page) < FILL_PAGE_LIMIT:
                return tuple(fills)
        raise SpotUnavailable("Spot fill history is incomplete")

    async def order_activity(
        self, symbol: str, start: datetime, end: datetime
    ) -> tuple[tuple[SpotOrder, ...], tuple[SpotFill, ...]]:
        params: dict[str, str | int] = {
            "symbol": symbol,
            "startTime": int(start.timestamp() * 1000),
            "endTime": int(end.timestamp() * 1000),
            "limit": 1000,
        }
        orders = await self._request(
            "GET", "/api/v3/allOrders", params, tuple[SpotOrder, ...], signed=True
        )
        fills = await self._request(
            "GET", "/api/v3/myTrades", params, tuple[SpotFill, ...], signed=True
        )
        if len(orders) >= 1000 or len(fills) >= 1000:
            raise SpotUnavailable("Spot history is incomplete")
        return orders, fills

    async def commissions(self, symbol: str) -> Commissions:
        return await self._request(
            "GET",
            "/api/v3/account/commission",
            {"symbol": symbol},
            Commissions,
            signed=True,
        )

    async def asset_limits(self, symbol: str) -> dict[str, Decimal]:
        response = await self._request(
            "GET", "/api/v3/myFilters", {"symbol": symbol}, dict, signed=True
        )
        try:
            rows = response["assetFilters"]
            if not isinstance(rows, list):
                raise ValueError
            limits = {}
            for row in rows:
                asset = row["asset"]
                if (
                    row["filterType"] != "MAX_ASSET"
                    or not SYMBOL.fullmatch(asset)
                    or asset in limits
                ):
                    raise ValueError
                limits[asset] = TypeAdapter(Positive).validate_python(row["limit"])
            return limits
        except (KeyError, TypeError, ValueError):
            raise SpotUnavailable(
                "Spot asset constraints could not be verified"
            ) from None

    async def book(self, symbol: str) -> Book:
        book = await self._request(
            "GET", "/api/v3/ticker/bookTicker", {"symbol": symbol}, Book
        )
        if book.symbol != symbol or book.bid > book.ask:
            raise SpotUnavailable("Spot quote could not be verified")
        return book

    async def depth(self, symbol: str) -> dict:
        return await self._request(
            "GET", "/api/v3/depth", {"symbol": symbol, "limit": 100}, dict
        )

    async def symbol_assets(self, symbol: str) -> tuple[str, str]:
        response = await self._request(
            "GET", "/api/v3/exchangeInfo", {"symbol": symbol}, SpotSymbolAssetsResponse
        )
        if len(response.symbols) != 1:
            raise SpotUnavailable("Spot symbol could not be verified")
        (details,) = response.symbols
        if details.symbol != symbol or details.base == details.quote:
            raise SpotUnavailable("Spot symbol could not be verified")
        return details.base, details.quote

    async def exchange_info(self, symbol: str) -> tuple[dict, tuple[dict, ...]]:
        response = await self._request(
            "GET", "/api/v3/exchangeInfo", {"symbol": symbol}, dict
        )
        try:
            (information,) = response["symbols"]
            if (
                not SYMBOL.fullmatch(symbol)
                or information["symbol"] != symbol
                or information["quoteAsset"] != "USDT"
                or information["isSpotTradingAllowed"] is not True
                or not isinstance(response["exchangeFilters"], list)
            ):
                raise ValueError
            return information, tuple(response["exchangeFilters"])
        except (KeyError, TypeError, ValueError):
            raise SpotUnavailable("Spot symbol could not be verified") from None

    async def average(self, symbol: str) -> tuple[int, Decimal, datetime]:
        row = await self._request("GET", "/api/v3/avgPrice", {"symbol": symbol}, dict)
        try:
            return (
                TypeAdapter(Identity).validate_python(row["mins"]),
                TypeAdapter(Positive).validate_python(row["price"]),
                datetime.fromtimestamp(row["closeTime"] / 1000, UTC),
            )
        except (KeyError, TypeError, ValueError, OverflowError):
            raise SpotUnavailable(
                "Spot reference price could not be verified"
            ) from None

    async def reference(self, symbol: str) -> tuple[Decimal, datetime] | None:
        row = await self._request(
            "GET",
            "/api/v3/referencePrice",
            {"symbol": symbol},
            dict,
            looking_up_reference=True,
        )
        try:
            if row["symbol"] != symbol:
                raise ValueError
            if row["referencePrice"] is None:
                return None
            return (
                TypeAdapter(Positive).validate_python(row["referencePrice"]),
                datetime.fromtimestamp(row["timestamp"] / 1000, UTC),
            )
        except (KeyError, TypeError, ValueError, OverflowError):
            raise SpotUnavailable(
                "Spot reference price could not be verified"
            ) from None

    async def last_trade(self, symbol: str) -> tuple[Decimal, datetime]:
        rows = await self._request(
            "GET", "/api/v3/trades", {"symbol": symbol, "limit": 1}, list[dict]
        )
        try:
            (row,) = rows
            return (
                TypeAdapter(Positive).validate_python(row["price"]),
                datetime.fromtimestamp(row["time"] / 1000, UTC),
            )
        except (KeyError, TypeError, ValueError, OverflowError):
            raise SpotUnavailable("Spot last trade could not be verified") from None

    async def submit(
        self,
        symbol: str,
        client_id: str,
        side: Literal["BUY", "SELL"],
        kind: Literal["LIMIT", "MARKET", "STOP_LOSS"],
        quantity: Decimal,
        *,
        limit: Decimal | None = None,
        stop: Decimal | None = None,
    ) -> None:
        params: dict[str, str | int] = {
            "symbol": symbol,
            "side": side,
            "type": kind,
            "quantity": format(quantity, "f"),
            "newClientOrderId": client_id,
            "newOrderRespType": "ACK",
        }
        if limit is not None:
            params.update(price=format(limit, "f"), timeInForce="IOC")
        if stop is not None:
            params["stopPrice"] = format(stop, "f")
        await self._request("POST", "/api/v3/order", params, dict, signed=True)

    async def cancel(self, symbol: str, exchange_id: int) -> None:
        await self._request(
            "DELETE",
            "/api/v3/order",
            {"symbol": symbol, "orderId": exchange_id},
            dict,
            signed=True,
        )
