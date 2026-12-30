from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from decimal import Context, Decimal, InvalidOperation, localcontext
from heapq import nlargest, nsmallest
from itertools import chain
from typing import Self

from app.core.market_constants import REQUIRED_BASES, MarketSettings

DAY_MS = 86_400_000
INTERVAL_MS = {
    "1m": 60_000,
    "5m": 300_000,
    "15m": 900_000,
    "1h": 3_600_000,
    "4h": 14_400_000,
    "1d": DAY_MS,
}
VOLUME_DAYS = 30
MAX_SCANNER_PAIRS = 20
BASIS_POINTS = Decimal(10_000)
ZERO = Decimal(0)
# Preserve full precision for products and sums of stored market values.
_MARKET_CONTEXT = Context(prec=80)
_MAX_BOOK_LEVELS_PER_SIDE = 20_000


@dataclass(frozen=True, slots=True)
class Instrument:
    symbol: str
    base_asset: str
    quote_asset: str
    trading: bool


@dataclass(frozen=True, slots=True)
class Candle:
    open_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    quote_volume: Decimal
    taker_buy_quote: Decimal | None = None


@dataclass(frozen=True, slots=True)
class Candidate:
    instrument: Instrument
    average_quote_volume: Decimal
    favorite: bool = False


def _exchange_int(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError("expected a nonnegative Binance integer")
    return value


def _decimal(value: object, *, positive: bool = False) -> Decimal:
    if not isinstance(value, (str, int, Decimal)) or isinstance(value, bool):
        raise ValueError("expected a Binance decimal")
    try:
        parsed = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("invalid Binance decimal") from exc
    if not parsed.is_finite() or parsed < ZERO or (positive and parsed == ZERO):
        raise ValueError("invalid Binance decimal")
    return parsed


def _asset_symbol(value: object) -> str:
    if not isinstance(value, str) or not value.isalnum() or value != value.upper():
        raise ValueError("invalid Binance asset or pair symbol")
    return value


def parse_instruments(raw: Mapping[str, object]) -> list[Instrument]:
    rows = raw.get("symbols")
    if not isinstance(rows, list):
        raise ValueError("expected Binance exchangeInfo symbols")
    instruments: list[Instrument] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError("invalid Binance symbol metadata")
        symbol = _asset_symbol(row.get("symbol"))
        if symbol in seen:
            raise ValueError("duplicate Binance symbol metadata")
        seen.add(symbol)
        status = row.get("status")
        spot_allowed = row.get("isSpotTradingAllowed")
        if not isinstance(status, str) or not isinstance(spot_allowed, bool):
            raise ValueError("missing Binance symbol status or Spot permission")
        instruments.append(
            Instrument(
                symbol,
                _asset_symbol(row.get("baseAsset")),
                _asset_symbol(row.get("quoteAsset")),
                status == "TRADING" and spot_allowed,
            )
        )
    return instruments


def parse_candles(raw: object, *, interval: str | None = None) -> list[Candle]:
    if not isinstance(raw, (list, tuple)):
        raise ValueError("expected Binance kline rows")
    period_ms = INTERVAL_MS[interval] if interval is not None else None
    candles: list[Candle] = []
    for row in raw:
        if not isinstance(row, (list, tuple)) or len(row) < 8:
            raise ValueError("invalid Binance kline")
        open_ms = _exchange_int(row[0])
        close_ms = _exchange_int(row[6])
        if close_ms <= open_ms or (
            period_ms is not None
            and (open_ms % period_ms or close_ms != open_ms + period_ms - 1)
        ):
            raise ValueError("invalid Binance kline times")
        candle = Candle(
            open_ms,
            _decimal(row[1], positive=True),
            _decimal(row[2], positive=True),
            _decimal(row[3], positive=True),
            _decimal(row[4], positive=True),
            _decimal(row[5]),
            _decimal(row[7]),
            _decimal(row[10]) if len(row) > 10 and row[10] is not None else None,
        )
        if (
            candle.taker_buy_quote is not None
            and candle.taker_buy_quote > candle.quote_volume
        ) or not (
            candle.low <= candle.open <= candle.high
            and candle.low <= candle.close <= candle.high
        ):
            raise ValueError("invalid Binance kline price range")
        candles.append(candle)
    return candles


def instrument_reason(instrument: Instrument, settings: MarketSettings) -> str | None:
    if instrument.quote_asset != "USDT":
        return "quote_not_usdt"
    if instrument.base_asset in settings.stablecoins:
        return "stablecoin_base"
    if not instrument.trading:
        return "market_inactive"
    return None


def listing_is_proven(
    evidence_ms: int | None, cutoff_ms: int, settings: MarketSettings
) -> bool:
    """Use an exchange-backed upper bound on when the instrument first traded."""
    return (
        evidence_ms is not None
        and 0 <= evidence_ms <= cutoff_ms - settings.listing_days * DAY_MS
    )


def average_daily_quote_volume(
    candles: Iterable[Candle], cutoff_ms: int
) -> Decimal | None:
    if cutoff_ms % DAY_MS:
        raise ValueError("ranking cutoff must be midnight UTC")
    start_ms = cutoff_ms - VOLUME_DAYS * DAY_MS
    completed: dict[int, Candle] = {}
    for candle in candles:
        if not start_ms <= candle.open_ms < cutoff_ms:
            continue
        if candle.open_ms % DAY_MS:
            return None
        if completed.setdefault(candle.open_ms, candle) != candle:
            return None
    if len(completed) != VOLUME_DAYS:
        return None
    return quote_volume_per_ranking_day(completed.values())


def quote_volume_per_ranking_day(candles: Iterable[Candle]) -> Decimal:
    with localcontext(_MARKET_CONTEXT):
        return sum((candle.quote_volume for candle in candles), ZERO) / VOLUME_DAYS


def candidate_for(
    instrument: Instrument, average_quote_volume: Decimal, settings: MarketSettings
) -> Candidate:
    return Candidate(
        instrument, average_quote_volume, instrument.base_asset in settings.favorites
    )


def select_candidates(candidates: Iterable[Candidate]) -> list[Candidate]:
    """Reserve slots among eligible input pairs and return them in volume rank."""
    with localcontext(_MARKET_CONTEXT):
        ranked = sorted(
            candidates,
            key=lambda pair: (-pair.average_quote_volume, pair.instrument.symbol),
        )
    if len({pair.instrument.symbol for pair in ranked}) != len(ranked):
        raise ValueError("duplicate scanner candidate")
    reserved = {
        base: pair.instrument.symbol
        for pair in reversed(ranked)
        if (base := pair.instrument.base_asset) in REQUIRED_BASES
    }
    reserved_symbols = set(reserved.values())
    remaining = MAX_SCANNER_PAIRS - len(reserved)
    selected: list[Candidate] = []
    for pair in ranked:
        if pair.instrument.symbol in reserved_symbols:
            selected.append(pair)
        elif remaining > 0:
            selected.append(pair)
            remaining -= 1
    return selected


class BookGap(ValueError):
    """The local book must be rebuilt with fresh snapshot and stream evidence."""


@dataclass(frozen=True, slots=True)
class BookMeasures:
    spread_bps: Decimal | None = None
    bid_depth: Decimal | None = None
    ask_depth: Decimal | None = None
    reason: str | None = None
    bid: Decimal | None = None
    ask: Decimal | None = None
    below_depth_floor: bool | None = None
    bid_window_complete: bool = False
    ask_window_complete: bool = False


def sufficient_liquidity(
    spread: Decimal | None,
    bid_depth: Decimal | None,
    ask_depth: Decimal | None,
    settings: MarketSettings,
) -> bool:
    return (
        spread is not None
        and 0 <= spread <= settings.max_spread_bps
        and bid_depth is not None
        and ask_depth is not None
        and min(bid_depth, ask_depth) >= settings.min_depth
    )


def _levels(raw: object) -> dict[Decimal, Decimal]:
    if not isinstance(raw, (list, tuple)):
        raise ValueError("expected Binance depth levels")
    levels: dict[Decimal, Decimal] = {}
    for row in raw:
        if not isinstance(row, (list, tuple)) or len(row) != 2:
            raise ValueError("invalid Binance depth level")
        price = _decimal(row[0], positive=True)
        if price in levels:
            raise ValueError("duplicate Binance depth price")
        levels[price] = _decimal(row[1])
    return levels


@dataclass(slots=True)
class Book:
    last_update_id: int
    _bids: dict[Decimal, Decimal]
    _asks: dict[Decimal, Decimal]
    _bid_floor: Decimal | None
    _ask_ceiling: Decimal | None
    _valid: bool = True

    @classmethod
    def snapshot(
        cls, raw: Mapping[str, object], *, depth_limit: int | None = None
    ) -> Self:
        """Create a point-in-time book. Pass the request limit to prove full sides."""
        update_id = _exchange_int(raw.get("lastUpdateId"))
        bids = _levels(raw.get("bids"))
        asks = _levels(raw.get("asks"))
        if depth_limit is not None and (
            depth_limit < 1 or len(bids) > depth_limit or len(asks) > depth_limit
        ):
            raise ValueError("invalid Binance depth snapshot size")
        if ZERO in bids.values() or ZERO in asks.values():
            raise ValueError("zero quantity in Binance depth snapshot")
        bid_floor = None
        ask_ceiling = None
        if depth_limit is None or len(bids) == depth_limit:
            bid_floor = min(bids, default=Decimal("Infinity"))
        if depth_limit is None or len(asks) == depth_limit:
            ask_ceiling = max(asks, default=Decimal("-Infinity"))
        return cls(update_id, bids, asks, bid_floor, ask_ceiling)

    @classmethod
    def from_buffered_snapshot(
        cls,
        raw: Mapping[str, object],
        buffered: Iterable[Mapping[str, object]],
        *,
        depth_limit: int | None = None,
        on_update: Callable[[Self, Mapping[str, object]], None] | None = None,
    ) -> Self:
        """Replay events collected in arrival order on one connection.

        The caller begins buffering before the REST read and discards the book
        if the connection changes or the buffer overflows. A snapshot older
        than the first buffered U must be fetched again. After ignoring events
        covered by the snapshot, every remaining event must cover the next ID.
        """
        book = cls.snapshot(raw, depth_limit=depth_limit)
        events = iter(buffered)
        first = next(events, None)
        if first is None:
            raise BookGap("missing buffered Binance depth updates")
        try:
            first_update_id = _exchange_int(first.get("U"))
        except ValueError as exc:
            raise BookGap("invalid buffered Binance depth update") from exc
        if book.last_update_id < first_update_id:
            raise BookGap("Binance depth snapshot precedes the stream buffer")
        for event in chain((first,), events):
            if book.apply(event) and on_update is not None:
                on_update(book, event)
        return book

    def apply(self, raw: Mapping[str, object]) -> bool:
        if not self._valid:
            raise BookGap("Binance depth book requires a new snapshot")
        try:
            first = _exchange_int(raw.get("U"))
            last = _exchange_int(raw.get("u"))
            if first > last or first > self.last_update_id + 1:
                raise BookGap("Binance depth update sequence has a gap")
            if last <= self.last_update_id:
                return False
            bids = _levels(raw.get("b"))
            asks = _levels(raw.get("a"))
        except ValueError as exc:
            self._valid = False
            if isinstance(exc, BookGap):
                raise
            raise BookGap("invalid Binance depth update") from exc

        for side, updates in ((self._bids, bids), (self._asks, asks)):
            for price, quantity in updates.items():
                if quantity:
                    side[price] = quantity
                else:
                    side.pop(price, None)
            if len(side) > _MAX_BOOK_LEVELS_PER_SIDE:
                self._valid = False
                raise BookGap("Binance depth book exceeded its level capacity")
        self.last_update_id = last
        return True

    def executable_levels(
        self, limit: int
    ) -> tuple[
        tuple[tuple[Decimal, Decimal], ...], tuple[tuple[Decimal, Decimal], ...]
    ]:
        bids = tuple(
            nlargest(
                limit,
                (
                    row
                    for row in self._bids.items()
                    if self._bid_floor is None or row[0] >= self._bid_floor
                ),
            )
        )
        asks = tuple(
            nsmallest(
                limit,
                (
                    row
                    for row in self._asks.items()
                    if self._ask_ceiling is None or row[0] <= self._ask_ceiling
                ),
            )
        )
        return bids, asks

    def executable_bid(self) -> Decimal | None:
        bid = max(self._bids, default=None)
        ask = min(self._asks, default=None)
        if (
            self._valid
            and bid is not None
            and (self._bid_floor is None or self._bid_floor <= bid)
            and (
                (ask is None and self._ask_ceiling is None)
                or (
                    ask is not None
                    and bid < ask
                    and (self._ask_ceiling is None or self._ask_ceiling >= ask)
                )
            )
        ):
            return bid
        return None

    def measure(self, settings: MarketSettings) -> BookMeasures:
        if not self._valid:
            return BookMeasures(reason="book_gap")
        bid = max(self._bids, default=None)
        ask = min(self._asks, default=None)
        empty_bid = bid is None and self._bid_floor is None
        empty_ask = ask is None and self._ask_ceiling is None
        if empty_bid or empty_ask:
            return BookMeasures(
                bid_depth=ZERO if empty_bid else None,
                ask_depth=ZERO if empty_ask else None,
                reason="book_missing",
                below_depth_floor=True,
                bid_window_complete=empty_bid,
                ask_window_complete=empty_ask,
            )
        if (self._bid_floor is not None and (bid is None or bid < self._bid_floor)) or (
            self._ask_ceiling is not None and (ask is None or ask > self._ask_ceiling)
        ):
            return BookMeasures(reason="book_depth_incomplete")
        if bid is None or ask is None:
            return BookMeasures(reason="book_missing")
        if bid >= ask:
            return BookMeasures(reason="book_crossed")

        with localcontext(_MARKET_CONTEXT):
            midpoint = (bid + ask) / 2
            scaled_spread = (ask - bid) * BASIS_POINTS
            spread = scaled_spread / midpoint
            distance = midpoint * settings.depth_window_bps / BASIS_POINTS
            minimum_price = midpoint - distance
            maximum_price = midpoint + distance
            bid_depth = sum(
                (
                    price * quantity
                    for price, quantity in self._bids.items()
                    if price >= minimum_price
                ),
                ZERO,
            )
            ask_depth = sum(
                (
                    price * quantity
                    for price, quantity in self._asks.items()
                    if price <= maximum_price
                ),
                ZERO,
            )
            bid_window_complete = (
                self._bid_floor is None or self._bid_floor <= minimum_price
            )
            ask_window_complete = (
                self._ask_ceiling is None or self._ask_ceiling >= maximum_price
            )

            low_depth = (bid_window_complete and bid_depth < settings.min_depth) or (
                ask_window_complete and ask_depth < settings.min_depth
            )
            depth_known = low_depth or min(bid_depth, ask_depth) >= settings.min_depth
            reason = None
            if scaled_spread > midpoint * settings.max_spread_bps:
                reason = "spread_too_wide"
            elif low_depth:
                reason = "depth_too_low"
            elif bid_depth < settings.min_depth or ask_depth < settings.min_depth:
                reason = "book_depth_incomplete"

        return BookMeasures(
            spread,
            bid_depth,
            ask_depth,
            reason,
            bid,
            ask,
            low_depth if depth_known else None,
            bid_window_complete,
            ask_window_complete,
        )
