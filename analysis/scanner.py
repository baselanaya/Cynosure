"""
Opportunity Scanner

Ranks instruments from the config watchlist by current opportunity score.
Only instruments explicitly listed in config.watchlist are ever traded —
the scanner reorders them, it does NOT discover new instruments outside
the watchlist. This prevents high-volume meme coins from sneaking in.

Ranking criteria:
  1. Relative strength vs BTC (RS score) — momentum quality
  2. Extreme funding rates — contrarian opportunity signal
"""

import asyncio
import logging

from utils import parse_json as _parse_json

logger = logging.getLogger("cynosure.scanner")


class CryptoScanner:
    def __init__(self, config, constellation):
        self.config = config
        self.constellation = constellation

    async def scan(self, max_results: int = 15) -> list[str]:
        """
        Returns the config watchlist reordered by opportunity score.
        Falls back to the static config watchlist on failure.
        Never adds instruments outside config.watchlist.
        """
        try:
            ranked = await self._rank_watchlist()
            return ranked
        except Exception as e:
            logger.warning(f"Scanner failed, using static watchlist: {e}")
            return list(self.config.watchlist)

    async def _rank_watchlist(self) -> list[str]:
        watchlist = list(self.config.watchlist)
        scored: dict[str, float] = {inst_id: 0.0 for inst_id in watchlist}

        # 1. Relative-strength scoring using live ticker data (watchlist only)
        try:
            raw = await self.constellation.call_tool(
                "okx__get_market_tickers", {"inst_type": "SWAP"}
            )
            data = _parse_json(raw)
            if isinstance(data, list):
                # Build a lookup of all returned tickers
                ticker_map = {t.get("inst_id"): t for t in data if t.get("inst_id")}

                btc_ticker = ticker_map.get("BTC-USDT-SWAP", {})
                btc_change_pct = float(btc_ticker.get("change_24h_pct", 0) or 0)

                for inst_id in watchlist:
                    t = ticker_map.get(inst_id)
                    if not t:
                        continue
                    change_pct = float(t.get("change_24h_pct", 0) or 0)
                    vol = float(t.get("vol_24h_usdt", 0) or 0)
                    # Volume component (liquidity check — capped so it doesn't dominate)
                    scored[inst_id] += min(vol / 1_000_000, 20)
                    # RS component — reward outperformers, penalise laggards
                    rs = change_pct - btc_change_pct
                    if rs > 1.0:
                        scored[inst_id] += rs * 3
                    elif rs < -2.0:
                        scored[inst_id] += rs  # penalty
        except Exception as e:
            logger.debug(f"Market ticker scoring failed: {e}")

        # 2. Funding rate extremes — contrarian opportunity on watchlist only (parallel)
        async def _funding_score(inst_id: str) -> tuple[str, int]:
            try:
                raw = await self.constellation.call_tool("okx__get_funding_rate", {"inst_id": inst_id})
                data = _parse_json(raw)
                return inst_id, 30 if "extreme" in data.get("signal", "") else 0
            except Exception:
                return inst_id, 0

        funding_results = await asyncio.gather(*[_funding_score(t) for t in watchlist])
        for inst_id, bonus in funding_results:
            scored[inst_id] += bonus

        return sorted(watchlist, key=lambda t: scored[t], reverse=True)
