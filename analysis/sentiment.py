"""
Sentiment Analysis Pipeline — Crypto Edition

Combines:
  1. News sentiment — VADER scoring of crypto headlines (when available)
  2. Funding rate signal — extreme funding rates as contrarian indicators
  3. OI momentum — rising/falling open interest as trend signal
"""

import logging

from utils import parse_json as _parse_json

logger = logging.getLogger("cynosure.sentiment")

try:
    from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer
    _vader = SentimentIntensityAnalyzer()
    _VADER_AVAILABLE = True
except ImportError:
    _VADER_AVAILABLE = False
    logger.warning(
        "vaderSentiment not installed — news sentiment disabled. "
        "Install with: pip install vaderSentiment"
    )


# ------------------------------------------------------------------
# News sentiment (best-effort — no hard dependency on external APIs)
# ------------------------------------------------------------------

async def analyze_news_sentiment(ticker: str, constellation) -> dict:
    """
    Score recent crypto headlines with VADER.
    ticker is an OKX instId like BTC-USDT-SWAP; we extract the base symbol.
    Returns direction, compound score, and headline count.
    """
    if not _VADER_AVAILABLE:
        return {"direction": "neutral", "score": 0.0, "headline_count": 0, "available": False}

    # Extract base symbol for news search (BTC-USDT-SWAP → BTC)
    base = ticker.split("-")[0]
    headlines = await _fetch_crypto_headlines(base, constellation)

    if not headlines:
        return {"direction": "neutral", "score": 0.0, "headline_count": 0, "available": True}

    scores = [_vader.polarity_scores(h)["compound"] for h in headlines]
    avg = sum(scores) / len(scores)

    if avg >= 0.05:
        direction = "bullish"
    elif avg <= -0.05:
        direction = "bearish"
    else:
        direction = "neutral"

    return {
        "direction": direction,
        "score": round(avg, 4),
        "headline_count": len(headlines),
        "sample": headlines[:2],
        "available": True,
    }


async def _fetch_crypto_headlines(base_symbol: str, constellation) -> list[str]:
    """
    Attempt to fetch crypto news headlines from any available MCP source.
    Fails gracefully — returns empty list if no news source is connected.
    """
    headlines: list[str] = []

    # Try OKX MCP news tool first (built-in, CryptoCompare free API)
    # then fall back to any other connected news MCP servers
    for tool_name, params in [
        ("okx__get_crypto_news", {"symbol": base_symbol, "limit": 10}),
        ("news__get_crypto_news", {"symbol": base_symbol, "limit": 10}),
        ("coingecko__get_news", {"symbol": base_symbol, "limit": 10}),
        ("cryptopanic__get_news", {"symbol": base_symbol, "limit": 10}),
    ]:
        try:
            raw = await constellation.call_tool(tool_name, params)
            data = _parse_json(raw)
            if isinstance(data, list):
                for item in data[:10]:
                    title = item.get("title") or item.get("headline", "")
                    if title:
                        headlines.append(title)
            if headlines:
                break
        except Exception:
            pass

    return headlines


# ------------------------------------------------------------------
# Funding rate signal
# ------------------------------------------------------------------

async def analyze_funding_rate(inst_id: str, constellation) -> dict:
    """
    Read the current perpetual swap funding rate and return a directional signal.

    Funding rate interpretation:
      Very positive (>0.1%)  → longs paying heavily → contrarian BEARISH signal
      Positive (0.02–0.1%)  → slight long bias → mild bearish lean
      Near zero (±0.02%)    → neutral, no strong signal
      Negative (<-0.05%)    → shorts paying → contrarian BULLISH signal
    """
    try:
        raw = await constellation.call_tool("okx__get_funding_rate", {"inst_id": inst_id})
        data = _parse_json(raw)

        if isinstance(data, dict) and "error" in data:
            return {"signal": "neutral", "rate": None, "available": False}

        rate = data.get("funding_rate", 0.0)
        signal = data.get("signal", "neutral")

        return {
            "signal": signal,
            "rate": rate,
            "rate_pct": round(rate * 100, 6),
            "next_rate": data.get("next_funding_rate"),
            "interpretation": data.get("interpretation", ""),
            "available": True,
        }
    except Exception as e:
        logger.debug(f"Funding rate unavailable for {inst_id}: {e}")
        return {"signal": "neutral", "rate": None, "available": False}


# ------------------------------------------------------------------
# Open interest momentum
# ------------------------------------------------------------------

async def analyze_oi_momentum(inst_id: str, constellation) -> dict:
    """
    Fetch current open interest. High OI with rising price = trend strength.
    Returns OI value and a basic trend signal.
    """
    try:
        raw = await constellation.call_tool("okx__get_open_interest", {"inst_id": inst_id})
        data = _parse_json(raw)

        if isinstance(data, dict) and "error" in data:
            return {"signal": "neutral", "oi_usdt": None, "available": False}

        oi_usdt = data.get("oi_usdt")
        return {
            "oi_contracts": data.get("oi_contracts"),
            "oi_usdt": oi_usdt,
            "available": True,
        }
    except Exception as e:
        logger.debug(f"OI unavailable for {inst_id}: {e}")
        return {"signal": "neutral", "oi_usdt": None, "available": False}


# ------------------------------------------------------------------
# Signal bonus
# ------------------------------------------------------------------

def sentiment_to_signal_bonus(news: dict, funding: dict) -> int:
    """
    Convert sentiment and funding rate results into a signals_aligned bonus/penalty.
    Returns -1, 0, or +1.
    """
    bonus = 0

    # News sentiment
    if news.get("direction") == "bullish" and news.get("headline_count", 0) >= 3:
        bonus += 1
    elif news.get("direction") == "bearish" and news.get("headline_count", 0) >= 3:
        bonus -= 1

    # Funding rate — contrarian signal
    funding_signal = funding.get("signal", "neutral")
    if funding_signal == "bullish_extreme":
        # Shorts paying a lot → contrarian BUY signal
        bonus += 1
    elif funding_signal == "bearish_extreme":
        # Longs paying a lot → contrarian SELL signal
        bonus -= 1

    return bonus
