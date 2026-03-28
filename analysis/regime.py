"""
Crypto Market Regime Detection

Runs periodically to classify current market conditions using BTC as the
market proxy (BTC dominates crypto correlation).

Regimes:
  BULL          — BTC above 20-period EMA, funding neutral/positive → full risk
  NEUTRAL       — Mixed signals → reduced size, raised confidence threshold
  BEAR          — BTC below 20-period EMA, funding negative → no new longs
  EXTREME_FEAR  — BTC crash (>5% in 1H) or extreme negative funding → halt entries

Uses OKX candles (no external API needed).
"""

import json
import logging
import math
import urllib.request
from dataclasses import dataclass, replace as dc_replace
from enum import Enum
from typing import Optional

from utils import parse_json as _parse_json

logger = logging.getLogger("cynosure.regime")


class MarketRegime(Enum):
    BULL = "bull"
    NEUTRAL = "neutral"
    BEAR = "bear"
    EXTREME_FEAR = "extreme_fear"


@dataclass
class RegimeConfig:
    regime: MarketRegime
    confidence_threshold: float
    position_size_multiplier: float
    allow_new_longs: bool
    description: str
    vol_kelly_mult: float = 1.0   # 3B: BTC realized-vol percentile Kelly multiplier

    def __str__(self) -> str:
        return (
            f"Regime: {self.regime.value.upper()} | "
            f"Conf threshold: {self.confidence_threshold:.0%} | "
            f"Size multiplier: {self.position_size_multiplier:.1f}x | "
            f"New longs: {'yes' if self.allow_new_longs else 'NO'}"
        )


_REGIME_DEFAULTS = {
    MarketRegime.BULL: RegimeConfig(
        regime=MarketRegime.BULL,
        confidence_threshold=0.65,
        position_size_multiplier=1.0,
        allow_new_longs=True,
        description="Bull market — BTC above EMA, normal risk settings.",
    ),
    MarketRegime.NEUTRAL: RegimeConfig(
        regime=MarketRegime.NEUTRAL,
        confidence_threshold=0.75,
        position_size_multiplier=0.75,
        allow_new_longs=True,
        description="Neutral market — mixed signals, moderate caution.",
    ),
    MarketRegime.BEAR: RegimeConfig(
        regime=MarketRegime.BEAR,
        confidence_threshold=0.78,
        position_size_multiplier=0.40,
        allow_new_longs=True,
        description="Bear market — BTC below EMA. Reduced size, higher threshold. Strong setups only.",
    ),
    MarketRegime.EXTREME_FEAR: RegimeConfig(
        regime=MarketRegime.EXTREME_FEAR,
        confidence_threshold=1.01,  # blocks all trades
        position_size_multiplier=0.0,
        allow_new_longs=False,
        description="Extreme fear — BTC crash or capitulation. All entries blocked.",
    ),
}


async def detect_regime(constellation) -> RegimeConfig:
    """
    Classify market regime using BTC-USDT-SWAP candles and funding rate.
    Falls back to NEUTRAL if data is unavailable.
    """
    btc_trend: Optional[str] = None   # "above_ema" | "below_ema"
    btc_1h_change: Optional[float] = None
    funding_signal: Optional[str] = None

    # --- BTC 1H candles — compute 20-period EMA trend ---
    try:
        raw = await constellation.call_tool(
            "okx__get_candles",
            {"inst_id": "BTC-USDT-SWAP", "bar": "1H", "limit": 25},
        )
        candles = _parse_json(raw)
        if isinstance(candles, list) and len(candles) >= 21:
            closes = [c["close"] for c in reversed(candles)]  # oldest first
            ema20 = _ema(closes, 20)
            current_price = closes[-1]
            prev_1h_price = closes[-2] if len(closes) >= 2 else current_price
            btc_1h_change = (current_price - prev_1h_price) / prev_1h_price * 100
            btc_trend = "above_ema" if current_price > ema20 else "below_ema"
            logger.info(
                f"BTC | ${current_price:,.0f} vs EMA20 ${ema20:,.0f} | {btc_trend}"
                f" | 1h={btc_1h_change:+.2f}%"
            )
    except Exception as e:
        logger.warning(f"Could not compute BTC trend: {e}")

    # --- BTC funding rate ---
    try:
        raw = await constellation.call_tool(
            "okx__get_funding_rate", {"inst_id": "BTC-USDT-SWAP"}
        )
        data = _parse_json(raw)
        funding_signal = data.get("signal", "neutral")
        logger.info(f"BTC funding | {data.get('rate_pct', 0):.4f}% | {funding_signal}")
    except Exception as e:
        logger.warning(f"Could not fetch BTC funding rate: {e}")

    # --- Fear & Greed Index (optional macro sentiment overlay) ---
    fg_value: Optional[int] = None
    try:
        import asyncio as _aio
        fg_data = await _aio.to_thread(_fetch_fear_greed_sync)
        fg_value = fg_data.get("value")
        if fg_value is not None:
            logger.info(f"F&G | {fg_value}/100 | {fg_data.get('label', '?')}")
    except Exception as e:
        logger.debug(f"F&G fetch in regime failed (non-fatal): {e}")

    regime = _classify(btc_trend, btc_1h_change, funding_signal, fg_value)
    vol_kelly_mult = await _compute_vol_kelly_mult(constellation)
    config = dc_replace(_REGIME_DEFAULTS[regime], vol_kelly_mult=vol_kelly_mult)
    logger.info(f"regime | {config}")
    return config


async def _compute_vol_kelly_mult(constellation) -> float:
    """
    Compute a Kelly multiplier based on BTC 30-day realized volatility percentile.

    Fetches 4H candles (limit=180 ≈ 30 days), computes rolling 7-day (42-bar)
    realized vol for each window, ranks the current window vs all historical windows.

      rv_pctl > 85 → high-vol  → Kelly × 0.7
      rv_pctl < 20 → low-vol   → Kelly × 1.1
      otherwise    → normal    → Kelly × 1.0
    """
    try:
        raw = await constellation.call_tool(
            "okx__get_candles",
            {"inst_id": "BTC-USDT-SWAP", "bar": "4H", "limit": 180},
        )
        candles = _parse_json(raw)
        if not isinstance(candles, list) or len(candles) < 50:
            return 1.0

        closes = [float(c["close"]) for c in reversed(candles)]
        import math as _math
        returns = [
            _math.log(closes[i] / closes[i - 1])
            for i in range(1, len(closes))
            if closes[i - 1] > 0
        ]

        # 42 bars × 4H = 7 days; annualise with 6 bars/day × 365 = 2190 bars/year
        window = 42
        rvols: list[float] = []
        for i in range(window, len(returns) + 1):
            chunk = returns[i - window : i]
            rv_ann = (sum(r ** 2 for r in chunk) / window) ** 0.5 * _math.sqrt(2190) * 100
            rvols.append(rv_ann)

        if len(rvols) < 5:
            return 1.0

        current_rv = rvols[-1]
        pctl = sum(1 for r in rvols if r <= current_rv) / len(rvols) * 100

        if pctl > 85:
            logger.info(
                f"vol | HIGH | rv={current_rv:.1f}% pctl={pctl:.0f}% | kelly×0.7"
            )
            return 0.7
        elif pctl < 20:
            logger.info(
                f"vol | LOW | rv={current_rv:.1f}% pctl={pctl:.0f}% | kelly×1.1"
            )
            return 1.1
        else:
            logger.info(
                f"vol | NORMAL | rv={current_rv:.1f}% pctl={pctl:.0f}% | kelly×1.0"
            )
            return 1.0

    except Exception as e:
        logger.warning(f"Vol Kelly mult computation failed (non-fatal): {e}")
        return 1.0


def _classify(
    btc_trend: Optional[str],
    btc_1h_change: Optional[float],
    funding_signal: Optional[str],
    fg_value: Optional[int] = None,
) -> MarketRegime:
    # Extreme fear: F&G in extreme fear territory (<15) signals panic
    # Only escalate to EXTREME_FEAR if BTC is also dropping (not a buy signal on its own)
    if fg_value is not None and fg_value < 15:
        if btc_1h_change is not None and btc_1h_change < -2.0:
            logger.info(f"F&G={fg_value} + BTC drop {btc_1h_change:.1f}% → EXTREME_FEAR")
            return MarketRegime.EXTREME_FEAR
        if btc_trend == "below_ema":
            logger.info(f"F&G={fg_value} + below EMA → BEAR")
            return MarketRegime.BEAR

    # Extreme greed (>85) + crowded funding → downgrade BULL to NEUTRAL (don't chase tops)
    if fg_value is not None and fg_value > 85 and funding_signal in ("bearish_extreme", "bearish_elevated"):
        logger.info(f"F&G={fg_value} + crowded funding → NEUTRAL")
        return MarketRegime.NEUTRAL

    # Extreme fear: BTC crashed >5% in the last hour
    if btc_1h_change is not None and btc_1h_change < -5.0:
        return MarketRegime.EXTREME_FEAR

    # Extreme fear: extreme positive funding (crowded longs) + active downtrend → cascade liquidations
    if funding_signal == "bearish_extreme" and btc_trend == "below_ema":
        if btc_1h_change is not None and btc_1h_change < -2.0:
            return MarketRegime.EXTREME_FEAR

    # Bear: BTC below 20H EMA — slow grind or active drop both count
    if btc_trend == "below_ema":
        if btc_1h_change is not None and btc_1h_change < -1.0:
            return MarketRegime.BEAR
        if btc_1h_change is None:
            return MarketRegime.NEUTRAL
        return MarketRegime.BEAR

    # Bull: BTC above EMA and funding not excessively crowded long
    if btc_trend == "above_ema" and funding_signal not in ("bearish_extreme",):
        return MarketRegime.BULL

    # Above EMA but crowded (extreme positive funding) → neutral caution
    return MarketRegime.NEUTRAL


def _fetch_fear_greed_sync() -> dict:
    """Fetch F&G index synchronously (called via asyncio.to_thread)."""
    try:
        url = "https://api.alternative.me/fng/?limit=1&format=json"
        req = urllib.request.Request(url, headers={"User-Agent": "Cynosure/1.0"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode())
        items = data.get("data", [])
        if not items:
            return {}
        d = items[0]
        return {"value": int(d.get("value", 50)), "label": d.get("value_classification", "Neutral")}
    except Exception:
        return {}


def _ema(values: list[float], period: int) -> float:
    """Simple EMA calculation."""
    if not values:
        return 0.0
    k = 2 / (period + 1)
    ema = values[0]
    for v in values[1:]:
        ema = v * k + ema * (1 - k)
    return ema


def get_fallback_regime() -> RegimeConfig:
    """Use when MCP servers are unavailable."""
    return _REGIME_DEFAULTS[MarketRegime.NEUTRAL]
