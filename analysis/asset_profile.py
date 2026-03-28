"""
Asset class classification for Cynosure instruments.

Single source of truth for which asset class each OKX perpetual belongs to.
Used by data_gatherer (signal fetch gating) and prompts (asset-specific context blocks).
"""

from enum import Enum


class AssetClass(Enum):
    CRYPTO = "crypto"
    STOCK = "stock"
    COMMODITY = "commodity"


_STOCK_TICKERS = frozenset({
    "SPY", "QQQ",
    "NVDA", "AAPL", "MSFT", "META", "GOOGL", "AMZN", "TSLA",
    "HOOD", "PLTR", "INTC", "MSTR", "MU", "SNDK", "CRCL", "COIN",
})

_COMMODITY_TICKERS = frozenset({"XAU", "XAG"})


def get_asset_class(inst_id: str) -> AssetClass:
    """Return the AssetClass for an OKX instId (e.g. 'BTC-USDT-SWAP' → CRYPTO)."""
    ticker = inst_id.split("-")[0]
    if ticker in _STOCK_TICKERS:
        return AssetClass.STOCK
    if ticker in _COMMODITY_TICKERS:
        return AssetClass.COMMODITY
    return AssetClass.CRYPTO
