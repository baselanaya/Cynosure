"""
Portfolio Correlation Guard

Prevents the agent from over-concentrating in highly correlated assets.
Example: BTC + ETH + SOL all dump together in risk-off crypto moves —
buying all three creates hidden leverage on a single macro theme.

Uses 24H hourly returns from OKX candles (via constellation).
Fails open on errors — never blocks a trade just because data is unavailable.
"""

import logging
from typing import Optional

from utils import parse_json as _parse_json

logger = logging.getLogger("cynosure.risk.correlation")


def check_correlation(
    proposed_ticker: str,
    current_positions: list[str],
    threshold: float = 0.85,
    returns_data: Optional[dict[str, list[float]]] = None,
) -> tuple[bool, Optional[str]]:
    """
    Check if proposed_ticker is dangerously correlated with any current holding.

    Args:
        proposed_ticker: OKX instrument ID (e.g. "ETH-USDT-SWAP")
        current_positions: list of OKX instrument IDs currently held
        threshold: correlation coefficient above which to block the trade
        returns_data: pre-fetched hourly returns dict {inst_id: [returns]}
                      Populated by the agent before calling this function.
                      If None or empty, the check is skipped (fail open).

    Returns:
        (is_safe, warning_message)
    """
    if not current_positions:
        return True, None

    if not returns_data or proposed_ticker not in returns_data:
        return True, None  # Fail open — no data

    try:
        proposed_returns = returns_data[proposed_ticker]
        if len(proposed_returns) < 10:
            return True, None

        for pos in current_positions:
            if pos == proposed_ticker or pos not in returns_data:
                continue

            pos_returns = returns_data[pos]
            corr = _pearson(proposed_returns, pos_returns)
            if corr is not None and corr >= threshold:
                return False, (
                    f"{proposed_ticker} is {corr:.0%} correlated with existing "
                    f"position {pos} (threshold {threshold:.0%}). "
                    f"Blocked to prevent hidden portfolio concentration."
                )

        return True, None

    except Exception as e:
        logger.debug(f"Correlation check failed for {proposed_ticker}: {e}")
        return True, None  # Fail open


def _pearson(a: list[float], b: list[float]) -> Optional[float]:
    """Compute Pearson correlation coefficient without numpy dependency."""
    n = min(len(a), len(b))
    if n < 5:
        return None

    a = a[-n:]
    b = b[-n:]
    mean_a = sum(a) / n
    mean_b = sum(b) / n

    num = sum((a[i] - mean_a) * (b[i] - mean_b) for i in range(n))
    den_a = sum((x - mean_a) ** 2 for x in a) ** 0.5
    den_b = sum((x - mean_b) ** 2 for x in b) ** 0.5

    if den_a == 0 or den_b == 0:
        return None
    return num / (den_a * den_b)


async def fetch_returns_for_correlation(
    tickers: list[str],
    constellation,
    lookback_hours: int = 30,   # matches pregather limit=30 so TTL cache is shared
) -> dict[str, list[float]]:
    """
    Fetch hourly candles for all tickers from OKX and compute hourly returns.
    Returns dict of {inst_id: [hourly_return_pct, ...]}
    limit=30 matches _pregather_ticker_data so both callers share the constellation TTL cache.
    """
    import asyncio

    async def _fetch_one(ticker: str) -> tuple[str, list[float]]:
        try:
            raw = await constellation.call_tool(
                "okx__get_candles",
                {"inst_id": ticker, "bar": "1H", "limit": lookback_hours},
            )
            candles = _parse_json(raw)
            if not isinstance(candles, list) or len(candles) < 5:
                return ticker, []
            closes = [c["close"] for c in reversed(candles)]  # oldest first
            returns = [
                (closes[i] - closes[i - 1]) / closes[i - 1]
                for i in range(1, len(closes))
                if closes[i - 1] > 0
            ]
            return ticker, returns
        except Exception as e:
            logger.debug(f"Could not fetch candles for correlation ({ticker}): {e}")
            return ticker, []

    pairs = await asyncio.gather(*[_fetch_one(t) for t in tickers])
    return {ticker: returns for ticker, returns in pairs if returns}
