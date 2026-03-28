"""
MarketBrief builder — parallel data fetch → expert pipeline → compact LLM brief.

Pipeline per instrument:
  1. Parallel MCP fetch: ticker, candles (15m/1H/4H), funding, OI, orderbook, news,
     signal history (DB)
  2. Parse raw candles → Candle objects (oldest-first)
  3. technical_expert.analyze() on each timeframe → HFT signal summaries
  4. forecaster.forecast() (TimesFM) on 1H closes → directional prediction
  5. orderbook_expert.analyze() on L2 snapshot → imbalance + whale wall summary
  6. Compute OI velocity, funding severity label
  7. Store computed signals to DB for cross-cycle trend history
  8. Return compact MarketBrief string (~300-500 chars) — all the LLM needs

The LLM receives only this brief, no raw data, no tools.
"""

import asyncio
import json
import logging
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone

import db
from . import forecaster
from . import orderbook_expert
from . import technical_expert
from .technical_expert import parse_candles, Candle
from .asset_profile import AssetClass, get_asset_class
from utils import parse_json as _parse_json

logger = logging.getLogger("cynosure.data_gatherer")


@dataclass
class GatherResult:
    brief: str
    atr_pct_avg: float
    tf_alignment: int
    dominant_direction: str
    tf_signals: list['technical_expert.TFSignal']
    direction_streak: int = 0     # consecutive 4H-aligned cycles: +N bullish, -N bearish, 0 mixed
    timesfm_1h: dict = None       # short-term forecast (1H→4H): direction, next_1step_pct, CI
    timesfm_4h: dict = None       # medium-term forecast (4H→24H): direction, horizon_pct, CI

    def __post_init__(self):
        if self.timesfm_1h is None:
            self.timesfm_1h = {}
        if self.timesfm_4h is None:
            self.timesfm_4h = {}


async def gather(inst_id: str, constellation, config,
                 asset_class: AssetClass | None = None) -> GatherResult:
    """
    Fetch and process all market data for inst_id.
    Returns a compact MarketBrief string guaranteed to be non-empty.
    Falls back gracefully on any fetch failure.

    asset_class: pass explicitly for performance; auto-detected if None.
    """
    if asset_class is None:
        asset_class = get_asset_class(inst_id)

    is_crypto     = asset_class == AssetClass.CRYPTO
    fetch_fg      = asset_class != AssetClass.COMMODITY  # stocks get F&G for extreme-fear gate

    async def safe(coro):
        try:
            return await coro
        except Exception as e:
            logger.debug(f"[{inst_id}] Data fetch failed (non-fatal): {e}")
            return {}

    async def _noop():
        return {}

    # --- 1. Parallel fetch (all in one round-trip) ---
    (
        ticker_raw, c15m_raw, c1h_raw, c4h_raw,
        funding_raw, oi_raw, ob_raw, news_raw, signal_history,
        fear_greed_raw, ls_ratio_raw, liq_raw,
    ) = await asyncio.gather(
        safe(constellation.call_tool("okx__get_ticker",        {"inst_id": inst_id})),
        safe(constellation.call_tool("okx__get_candles",       {"inst_id": inst_id, "bar": "15m", "limit": 200})),
        safe(constellation.call_tool("okx__get_candles",       {"inst_id": inst_id, "bar": "1H",  "limit": 300})),
        safe(constellation.call_tool("okx__get_candles",       {"inst_id": inst_id, "bar": "4H",  "limit": 200})),
        safe(constellation.call_tool("okx__get_funding_rate",  {"inst_id": inst_id})) if is_crypto else _noop(),
        safe(constellation.call_tool("okx__get_open_interest", {"inst_id": inst_id})) if is_crypto else _noop(),
        safe(constellation.call_tool("okx__get_orderbook",     {"inst_id": inst_id, "depth": 20})),
        safe(constellation.call_tool("okx__get_crypto_news",   {"symbol": inst_id.split("-")[0], "limit": 10})) if is_crypto else _noop(),
        asyncio.to_thread(db.get_signal_trend_summary, inst_id),
        safe(asyncio.to_thread(_fetch_fear_greed))          if fetch_fg   else _noop(),
        safe(asyncio.to_thread(_fetch_ls_ratio, inst_id.split("-")[0])) if is_crypto else _noop(),
        safe(constellation.call_tool("okx__get_liquidation_orders", {"inst_id": inst_id, "limit": 10})) if is_crypto else _noop(),
    )

    # --- 2. Parse candles ---
    candles_15m = parse_candles(c15m_raw)
    candles_1h  = parse_candles(c1h_raw)
    candles_4h  = parse_candles(c4h_raw)

    # --- 3. Technical expert + TimesFM (1H short-term + 4H medium-term) ---
    closes_1h = [c.close for c in candles_1h]
    closes_4h = [c.close for c in candles_4h]
    timesfm_result, timesfm_4h_result = await asyncio.gather(
        forecaster.forecast(closes_1h if len(closes_1h) >= 10 else [], horizon=4),
        forecaster.forecast(closes_4h if len(closes_4h) >= 10 else [], horizon=6),
    )

    sig_15m = technical_expert.analyze("15m", candles_15m)
    sig_1h  = technical_expert.analyze("1H",  candles_1h)
    sig_4h  = technical_expert.analyze("4H",  candles_4h)
    report  = technical_expert.build_report([sig_15m, sig_1h, sig_4h])

    # --- 4. Orderbook expert ---
    ob_summary = orderbook_expert.analyze(ob_raw)

    # --- 5. Parse market-level data ---
    ticker  = _parse_json(ticker_raw)
    funding = _parse_json(funding_raw)
    oi      = _parse_json(oi_raw)

    price      = _get_price(ticker)
    change_24h = float(ticker.get("change_24h_pct", 0) or 0)
    vol_24h    = ticker.get("vol_24h_usdt", ticker.get("vol_24h", "?"))

    fr_rate   = float(funding.get("funding_rate", 0) or 0)
    fr_pct    = fr_rate * 100
    fr_signal = funding.get("signal", "neutral")
    fr_label  = _funding_label(fr_pct, fr_signal)
    fr_next   = funding.get("next_funding_time", "")

    oi_usd      = oi.get("oi_usd", oi.get("oi_contracts", "?"))
    oi_vel_pct  = _oi_velocity_pct(candles_4h)  # volume-based proxy
    oi_delta    = _oi_delta_label(oi_vel_pct, report.dominant_direction)

    news_line      = _format_news(news_raw)
    timesfm_str    = forecaster.format_for_prompt(timesfm_result,    bar="1H")
    timesfm_4h_str = forecaster.format_for_prompt(timesfm_4h_result, bar="4H")
    fg_line        = _format_fear_greed(fear_greed_raw)
    ls_line        = _format_ls_ratio(ls_ratio_raw)
    liq_line       = _format_liquidations(liq_raw, price)

    # --- 6. Store computed signals to DB (enables cross-cycle trend history) ---
    _store_signals(inst_id, sig_1h, sig_4h, timesfm_result, timesfm_4h_result)

    # Query streak AFTER storing current cycle so this cycle is included in the count
    direction_streak = db.get_direction_streak(inst_id)

    # --- 7. Build compact MarketBrief ---
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    sections = [
        f"=== {inst_id} [{now_utc}] ===",
        f"Price: ${price:,.4f} | 24h: {change_24h:+.1f}% | Vol24h: {_fmt_vol(vol_24h)}",
        "",
        "Technical signals:",
        report.brief,
        "",
        f"TimesFM(1H→4H): {timesfm_str}",
        f"TimesFM(4H→24H): {timesfm_4h_str}",
        "",
        "Market structure:",
        f"  Funding: {fr_pct:+.4f}%/8h → {fr_label}",
        f"  OI: {_fmt_oi(oi_usd)} | OI delta: {oi_delta} ({oi_vel_pct:+.1f}%)",
        f"  Orderbook: {ob_summary}",
        f"  Signal streak: {_streak_label(direction_streak)}",
        f"  Fear&Greed: {fg_line}",
        f"  Long/Short: {ls_line}",
        f"  Liquidations: {liq_line}",
        "",
        f"News: {news_line}",
    ]

    if signal_history:
        sections += ["", f"Signal history (last 3 cycles):\n{signal_history}"]

    return GatherResult(
        brief="\n".join(sections),
        atr_pct_avg=report.atr_pct_avg,
        tf_alignment=report.tf_alignment,
        dominant_direction=report.dominant_direction,
        tf_signals=[sig_15m, sig_1h, sig_4h],
        direction_streak=direction_streak,
        timesfm_1h=timesfm_result   if isinstance(timesfm_result,   dict) else {},
        timesfm_4h=timesfm_4h_result if isinstance(timesfm_4h_result, dict) else {},
    )


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------


def _get_price(ticker: dict) -> float:
    bid = float(ticker.get("bid") or 0)
    ask = float(ticker.get("ask") or 0)
    if bid and ask:
        return (bid + ask) / 2.0
    return float(ticker.get("last", 0) or 0)


def _funding_label(fr_pct: float, signal: str) -> str:
    """Human-readable funding severity tag."""
    if fr_pct > 0.10:
        return "EXTREME BULLISH — longs severely crowded, reversal risk HIGH"
    if fr_pct > 0.05:
        return "elevated bullish — longs crowded"
    if fr_pct > 0.03:
        return "mild bullish — slight long bias"
    if fr_pct < -0.05:
        return "EXTREME BEARISH — shorts severely crowded, squeeze risk HIGH"
    if fr_pct < -0.02:
        return "elevated bearish — shorts crowded"
    return "neutral — balanced positioning"


def _oi_delta_label(oi_vel_pct: float, price_direction: str) -> str:
    """
    Classify OI delta regime based on volume velocity (OI proxy) + price direction.
    OI expanding + price up   = bullish_expansion  (new longs entering — confirms move)
    OI expanding + price down = bearish_expansion  (new shorts entering — confirms down)
    OI contracting            = unwinding          (positions closing — weakening trend)
    """
    if oi_vel_pct > 10:
        return "bullish_expansion" if price_direction == "bullish" else "bearish_expansion"
    if oi_vel_pct < -10:
        return "unwinding"
    return "neutral"


def _oi_velocity_pct(candles_4h: list[Candle]) -> float:
    """
    Proxy for OI velocity: rate of change of 4H volume (recent 5 bars vs prior 5).
    Positive = expanding activity (fresh capital), negative = contracting.
    Note: This uses volume as a proxy since the OKX API returns a single OI snapshot.
    """
    if len(candles_4h) < 10:
        return 0.0
    recent_vol = sum(c.volume for c in candles_4h[-5:])
    prior_vol  = sum(c.volume for c in candles_4h[-10:-5])
    if prior_vol == 0:
        return 0.0
    return (recent_vol - prior_vol) / prior_vol * 100.0


def _fmt_vol(vol) -> str:
    try:
        v = float(vol)
        if v >= 1e9: return f"${v / 1e9:.1f}B"
        if v >= 1e6: return f"${v / 1e6:.0f}M"
        return f"${v:,.0f}"
    except Exception:
        return str(vol)


def _fmt_oi(oi) -> str:
    try:
        v = float(oi)
        if v >= 1e9: return f"${v / 1e9:.2f}B"
        if v >= 1e6: return f"${v / 1e6:.0f}M"
        return f"${v:,.0f}"
    except Exception:
        return str(oi)


def _streak_label(streak: int) -> str:
    if streak >= 3:
        return f"BULLISH {streak} cycles — strong confirmation"
    if streak == 2:
        return "BULLISH 2 cycles — confirmed"
    if streak == 1:
        return "BULLISH 1 cycle — fresh signal, unconfirmed"
    if streak == 0:
        return "mixed/neutral"
    if streak == -1:
        return "BEARISH 1 cycle — fresh shift"
    if streak == -2:
        return "BEARISH 2 cycles — confirmed"
    return f"BEARISH {abs(streak)} cycles — strong confirmation"


def _format_news(raw) -> str:
    if not raw:
        return "No recent news."
    try:
        data = _parse_json(raw)
        if not isinstance(data, list) or not data:
            return "No recent news."

        from datetime import datetime, timezone
        now_ts = datetime.now(timezone.utc).timestamp()
        cutoff = now_ts - 86400  # 24-hour filter — older news is stale

        parts = []
        for item in data:
            if not item.get("title"):
                continue
            pub = item.get("published_on", 0)
            if pub and pub < cutoff:
                continue  # skip stale articles

            title = item["title"][:80]
            sentiment = item.get("sentiment", "")
            source = item.get("source", "")

            # Age label
            age_secs = now_ts - pub if pub else 0
            if age_secs < 3600:
                age = f"{int(age_secs / 60)}m ago"
            elif age_secs < 86400:
                age = f"{int(age_secs / 3600)}h ago"
            else:
                age = "today"

            # Sentiment tag — only include when non-neutral
            sent_tag = ""
            if sentiment == "positive":
                sent_tag = " [+]"
            elif sentiment == "negative":
                sent_tag = " [-]"

            parts.append(f"[{age}]{sent_tag} {title} ({source})")
            if len(parts) >= 5:
                break

        return "\n  ".join(parts) if parts else "No recent news (last 24h)."
    except Exception:
        pass
    return "No recent news."


def _fetch_fear_greed() -> dict:
    """
    Fetch Crypto Fear & Greed Index from Alternative.me (free, no API key).
    Returns {value: int (0-100), label: str, yesterday: int}.
    """
    try:
        url = "https://api.alternative.me/fng/?limit=2&format=json"
        req = urllib.request.Request(url, headers={"User-Agent": "Cynosure/1.0"})
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = json.loads(resp.read().decode())
        items = data.get("data", [])
        if not items:
            return {}
        today = items[0]
        result = {
            "value": int(today.get("value", 50)),
            "label": today.get("value_classification", "Neutral"),
        }
        if len(items) > 1:
            result["yesterday"] = int(items[1].get("value", 50))
        return result
    except Exception as e:
        logger.debug(f"Fear & Greed fetch failed (non-fatal): {e}")
        return {}


def _format_fear_greed(raw: dict) -> str:
    if not raw or not isinstance(raw, dict):
        return "N/A"
    val = raw.get("value", 50)
    label = raw.get("label", "Neutral")
    yest = raw.get("yesterday")
    trend = ""
    if yest is not None:
        diff = val - yest
        trend = f" ({diff:+d} vs yesterday)"
    return f"{val}/100 ({label}){trend}"


def _fetch_ls_ratio(symbol: str) -> dict:
    """
    Fetch global long/short ratio from CoinGlass (free tier, no key required for aggregate).
    Aggregates across top exchanges. Returns {long_pct, short_pct, ratio}.
    """
    # Map OKX base symbol to CoinGlass symbol format
    symbol_map = {
        "SHIB": "SHIB", "PEPE": "PEPE", "FLOKI": "FLOKI", "BONK": "BONK",
        "DOGS": "DOGS", "NEIRO": "NEIRO", "TURBO": "TURBO", "MOODENG": "MOODENG",
    }
    cg_symbol = symbol_map.get(symbol, symbol)
    try:
        url = f"https://open-api.coinglass.com/public/v2/global_long_short_account_ratio?symbol={cg_symbol}&interval=1h&limit=1"
        req = urllib.request.Request(url, headers={
            "User-Agent": "Cynosure/1.0",
            "Accept": "application/json",
        })
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = json.loads(resp.read().decode())
        items = data.get("data", [])
        if not items:
            return {}
        d = items[-1]
        long_pct = float(d.get("longAccount", 0.5)) * 100
        short_pct = float(d.get("shortAccount", 0.5)) * 100
        ratio = float(d.get("longShortRatio", 1.0))
        return {"long_pct": round(long_pct, 1), "short_pct": round(short_pct, 1), "ratio": round(ratio, 3)}
    except Exception as e:
        logger.debug(f"Long/Short ratio fetch failed for {symbol} (non-fatal): {e}")
        return {}


def _format_ls_ratio(raw: dict) -> str:
    if not raw or not isinstance(raw, dict):
        return "N/A"
    long_pct = raw.get("long_pct", 50.0)
    short_pct = raw.get("short_pct", 50.0)
    ratio = raw.get("ratio", 1.0)
    if long_pct > 60:
        bias = " → CROWDED LONG (contrarian bearish)"
    elif short_pct > 60:
        bias = " → CROWDED SHORT (contrarian bullish)"
    else:
        bias = " → balanced"
    return f"Long {long_pct:.1f}% / Short {short_pct:.1f}% (ratio {ratio:.2f}){bias}"


def _format_liquidations(raw, current_price: float) -> str:
    """
    Summarize recent large liquidation events.
    'buy' side = short position was liquidated (bullish cascade exhaustion).
    'sell' side = long position was liquidated (bearish cascade / flush).
    """
    if not raw:
        return "N/A"
    try:
        events = _parse_json(raw)
        if not isinstance(events, list) or not events:
            return "No recent large liquidations."

        long_liq = [e for e in events if e.get("side") == "sell"]   # longs liquidated
        short_liq = [e for e in events if e.get("side") == "buy"]   # shorts liquidated

        # Find nearest liquidation cluster to current price (within 5%)
        nearby = []
        if current_price > 0:
            for e in events:
                bk_px = e.get("bk_price", 0)
                if bk_px > 0 and abs(bk_px - current_price) / current_price < 0.05:
                    nearby.append(bk_px)

        parts = []
        if long_liq:
            parts.append(f"{len(long_liq)} long flush(es)")
        if short_liq:
            parts.append(f"{len(short_liq)} short squeeze(s)")
        if nearby:
            avg_nearby = sum(nearby) / len(nearby)
            dist = (avg_nearby - current_price) / current_price * 100
            parts.append(f"cluster near ${avg_nearby:.4f} ({dist:+.1f}% from price)")

        return ", ".join(parts) if parts else "No significant patterns."
    except Exception:
        return "N/A"


def _store_signals(
    inst_id: str,
    sig_1h: "technical_expert.TFSignal",
    sig_4h: "technical_expert.TFSignal",
    timesfm_result: dict,
    timesfm_1d_result: dict,
):
    """Persist computed signals to DB so cross-cycle trend history is available."""
    try:
        if sig_1h.rsi != 50.0:
            rsi_dir = "bearish" if sig_1h.rsi > 65 else "bullish" if sig_1h.rsi < 35 else "neutral"
            db.record_signal(inst_id, "computed", "rsi_1h", sig_1h.rsi, rsi_dir)
        db.record_signal(inst_id, "computed", "ema_1h", sig_1h.ema_alignment, sig_1h.ema_alignment.replace("mixed", "neutral"))
        db.record_signal(inst_id, "computed", "ofi_1h", sig_1h.ofi, "bullish" if sig_1h.ofi > 0.05 else "bearish" if sig_1h.ofi < -0.05 else "neutral")
        db.record_signal(inst_id, "computed", "direction_4h", sig_4h.direction, sig_4h.direction)
        if timesfm_result:
            db.record_signal(inst_id, "timesfm", "timesfm_4h", timesfm_result, timesfm_result.get("direction", "neutral"))
        if timesfm_1d_result:
            db.record_signal(inst_id, "timesfm", "timesfm_1d", timesfm_1d_result, timesfm_1d_result.get("direction", "neutral"))
    except Exception as e:
        logger.debug(f"[{inst_id}] Signal storage failed (non-fatal): {e}")
