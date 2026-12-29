from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator

REQUIRED_BASES = frozenset({"BTC", "ETH", "SOL", "ZEC"})
DEFAULT_FAVORITES = frozenset({"BTC", "ETH", "SOL", "ZEC"})
DEFAULT_LISTING_DAYS = 90
DEFAULT_MIN_QUOTE_VOLUME = Decimal("5000000")
DEFAULT_MAX_SPREAD_BPS = Decimal("10")
DEFAULT_MIN_DEPTH = Decimal("5000")
DEFAULT_DEPTH_WINDOW_BPS = Decimal("10")

# Binance's stablecoin category and EEA stablecoin notice identify the pegged
# assets, including commodity-backed PAXG and legacy USTC. CoinGecko independently
# classifies the fiat, synthetic, and commodity pegs.
# https://www.binance.com/en/price/stablecoins
# https://www.binance.com/en-PH/support/announcement/detail/bcaa1f68d6a6450099056ff694ad6c46
# https://www.coingecko.com/en/categories/stablecoins
DEFAULT_STABLECOINS = frozenset(
    {
        "AEUR",
        "BUSD",
        "DAI",
        "EURC",
        "EURI",
        "FDUSD",
        "PAXG",
        "PYUSD",
        "RLUSD",
        "TUSD",
        "U",
        "USD1",
        "USDC",
        "USDE",
        "USDP",
        "USDS",
        "USDT",
        "USTC",
        "XAUT",
        "XUSD",
    }
)


class MarketSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, validate_default=True)

    listing_days: int = Field(default=DEFAULT_LISTING_DAYS, ge=1)
    min_quote_volume: Decimal = Field(default=DEFAULT_MIN_QUOTE_VOLUME, gt=0)
    max_spread_bps: Decimal = Field(default=DEFAULT_MAX_SPREAD_BPS, gt=0, lt=20_000)
    min_depth: Decimal = Field(default=DEFAULT_MIN_DEPTH, gt=0)
    depth_window_bps: Decimal = Field(default=DEFAULT_DEPTH_WINDOW_BPS, gt=0, lt=10_000)
    stablecoins: frozenset[str] = DEFAULT_STABLECOINS
    favorites: frozenset[str] = DEFAULT_FAVORITES

    @field_validator("stablecoins", "favorites")
    @classmethod
    def validate_base_assets(cls, values: frozenset[str]) -> frozenset[str]:
        symbols = frozenset(value.strip().upper() for value in values)
        if any(not symbol.isalnum() or len(symbol) > 32 for symbol in symbols):
            raise ValueError("base assets must be alphanumeric symbols")
        return symbols


MARKET_SETTINGS = MarketSettings()
