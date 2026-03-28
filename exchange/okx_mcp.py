"""
OKX MCP Server — exposes OKX crypto exchange tools to the Cynosure agent.

Tools:
  get_ticker         — current price, bid/ask, 24h volume and change
  get_candles        — OHLCV bars for any timeframe
  get_orderbook      — top N levels of bid/ask depth
  get_funding_rate   — current and predicted funding rate (perpetual swaps)
  get_open_interest  — total open interest in contracts and USD
  get_account        — USDT balance and total equity
  list_positions     — open positions with unrealized PnL
  create_order       — place market or limit order (notional USDT sizing)
  get_fills          — recent filled orders for outcome tracking
  get_instruments    — contract specs (ctVal, tickSz, lotSz)

Run standalone for testing:
    OKX_API_KEY=... OKX_SECRET_KEY=... OKX_PASSPHRASE=... OKX_FLAG=1 python okx_mcp.py
"""

import asyncio
import json
import logging
import math
import os
import sys
import time
from typing import Any

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("okx_mcp")

# ---------------------------------------------------------------------------
# OKX client initialisation
# ---------------------------------------------------------------------------

API_KEY = os.environ.get("OKX_API_KEY", "")
SECRET_KEY = os.environ.get("OKX_SECRET_KEY", "")
PASSPHRASE = os.environ.get("OKX_PASSPHRASE", "")
FLAG = os.environ.get("OKX_FLAG", "1")  # "1" = demo, "0" = live

try:
    import okx.MarketData as MarketData
    import okx.Account as Account
    import okx.Trade as Trade
    import okx.PublicData as PublicData

    marketAPI = MarketData.MarketAPI(API_KEY, SECRET_KEY, PASSPHRASE, False, FLAG)
    accountAPI = Account.AccountAPI(API_KEY, SECRET_KEY, PASSPHRASE, False, FLAG)
    tradeAPI = Trade.TradeAPI(API_KEY, SECRET_KEY, PASSPHRASE, False, FLAG)
    publicAPI = PublicData.PublicAPI(flag=FLAG)
    _OKX_AVAILABLE = True
except ImportError:
    _OKX_AVAILABLE = False
    logger.error("python-okx not installed. Run: pip install python-okx")


def _ok(result: Any) -> dict:
    """Unwrap OKX REST response; raise on API error."""
    if isinstance(result, dict):
        if result.get("code") != "0":
            raise RuntimeError(f"OKX API error {result.get('code')}: {result.get('msg')}")
        return result
    return result


def _json(obj: Any) -> str:
    return json.dumps(obj, default=str)


# ---------------------------------------------------------------------------
# MCP server
# ---------------------------------------------------------------------------

server = Server("okx")


@server.list_tools()
async def list_tools() -> list[Tool]:
    return [
        Tool(
            name="get_ticker",
            description=(
                "Get current market data for an OKX instrument: last price, bid, ask, "
                "24h volume (in USDT), 24h change %, open interest (for swaps). "
                "instId examples: BTC-USDT-SWAP, ETH-USDT, SOL-USDT-SWAP"
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "inst_id": {"type": "string", "description": "OKX instrument ID e.g. BTC-USDT-SWAP"}
                },
                "required": ["inst_id"],
            },
        ),
        Tool(
            name="get_candles",
            description=(
                "Get OHLCV candle data for an instrument. "
                "bar values: 1m, 5m, 15m, 30m, 1H, 4H, 1D. Default limit 100 candles."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "inst_id": {"type": "string"},
                    "bar": {"type": "string", "description": "Timeframe: 1m 5m 15m 1H 4H 1D", "default": "1H"},
                    "limit": {"type": "integer", "description": "Number of candles (max 300)", "default": 100},
                },
                "required": ["inst_id"],
            },
        ),
        Tool(
            name="get_orderbook",
            description="Get top N bid/ask levels for an instrument.",
            inputSchema={
                "type": "object",
                "properties": {
                    "inst_id": {"type": "string"},
                    "depth": {"type": "integer", "description": "Levels per side (max 20)", "default": 10},
                },
                "required": ["inst_id"],
            },
        ),
        Tool(
            name="get_funding_rate",
            description=(
                "Get current and predicted funding rate for a perpetual swap. "
                "Positive funding = longs pay shorts (bearish signal at extremes). "
                "Negative funding = shorts pay longs (bullish contrarian signal)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "inst_id": {"type": "string", "description": "Perpetual swap instId e.g. BTC-USDT-SWAP"}
                },
                "required": ["inst_id"],
            },
        ),
        Tool(
            name="get_open_interest",
            description=(
                "Get total open interest for a perpetual swap in contracts and USD equivalent. "
                "Rising OI + rising price = trend continuation signal."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "inst_id": {"type": "string"}
                },
                "required": ["inst_id"],
            },
        ),
        Tool(
            name="get_account",
            description=(
                "Get account balance: total equity in USDT, available margin, "
                "unrealized PnL, and per-currency breakdown."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="list_positions",
            description=(
                "List all open positions: instrument, side, size, entry price, "
                "mark price, unrealized PnL, liquidation price, leverage."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="create_order",
            description=(
                "Place a market or limit order on OKX. "
                "Specify notional_usdt to have the server compute contract quantity automatically. "
                "For perpetual swaps (instId ending in -SWAP), tdMode should be 'cross' or 'isolated'. "
                "For spot, tdMode should be 'cash'."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "inst_id": {"type": "string", "description": "e.g. BTC-USDT-SWAP"},
                    "side": {"type": "string", "enum": ["buy", "sell"]},
                    "order_type": {"type": "string", "enum": ["market", "limit"], "default": "market"},
                    "notional_usdt": {"type": "number", "description": "Order size in USDT (server converts to contracts). Use this OR sz_contracts."},
                    "sz_contracts": {"type": "number", "description": "Exact contract count — use for precise SELL_ALL closes instead of notional_usdt."},
                    "price": {"type": "number", "description": "Current mark price — required when using notional_usdt to compute contract qty"},
                    "limit_price": {"type": "number", "description": "Limit price (required if order_type=limit)"},
                    "td_mode": {"type": "string", "description": "Trade mode: cross|isolated|cash", "default": "isolated"},
                    "reduce_only": {"type": "boolean", "description": "True to close an existing position", "default": False},
                    "lever": {"type": "integer", "description": "Leverage (default 1 = no leverage)", "default": 1},
                },
                "required": ["inst_id", "side"],
            },
        ),
        Tool(
            name="get_fills",
            description=(
                "Get recent filled orders (last 6 hours). Used for outcome tracking "
                "to compute realized P&L on closed positions."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "inst_id": {"type": "string", "description": "Filter by instrument (optional)"},
                    "limit": {"type": "integer", "default": 100},
                },
            },
        ),
        Tool(
            name="place_algo_order",
            description=(
                "Place a stop-loss + take-profit OCO (one-cancels-other) algo order on OKX. "
                "Use this INSTEAD of plain limit orders for stop-loss and take-profit on open positions. "
                "Both legs are parked off-book and only trigger when the market hits the respective price. "
                "When one fills, the other is automatically cancelled. Always use reduce_only=True."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "inst_id":       {"type": "string", "description": "OKX instrument ID e.g. BTC-USDT-SWAP"},
                    "side":          {"type": "string", "enum": ["buy", "sell"], "default": "sell"},
                    "sz_contracts":  {"type": "number", "description": "Direct contract quantity — bypasses notional sizing. Provide this OR notional_usdt+price."},
                    "notional_usdt": {"type": "number", "description": "Order size in USDT (used with price to compute sz when sz_contracts is absent)"},
                    "price":         {"type": "number", "description": "Current price in USDT (used with notional_usdt to compute sz)"},
                    "sl_trigger_px": {"type": "number", "description": "Stop-loss trigger price"},
                    "tp_trigger_px": {"type": "number", "description": "Take-profit trigger price"},
                    "td_mode":       {"type": "string", "enum": ["isolated", "cross"], "default": "isolated"},
                },
                "required": ["inst_id", "sl_trigger_px", "tp_trigger_px"],
            },
        ),
        Tool(
            name="get_instruments",
            description=(
                "Get contract specifications for an instrument: contract value (ctVal), "
                "minimum order size (minSz), tick size (tickSz). Useful for position sizing."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "inst_id": {"type": "string"}
                },
                "required": ["inst_id"],
            },
        ),
        Tool(
            name="get_market_tickers",
            description=(
                "Get tickers for all instruments of a given type, ranked by 24h volume. "
                "Useful for the scanner to find highest-volume movers. "
                "inst_type: SWAP (perpetuals) or SPOT."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "inst_type": {"type": "string", "enum": ["SWAP", "SPOT"], "default": "SWAP"}
                },
            },
        ),
        Tool(
            name="get_liquidation_orders",
            description=(
                "Get recent large liquidation orders for a perpetual swap (public, no auth). "
                "Returns the last N large forced liquidations: price, size, side (long/short liquidated). "
                "Large liquidation clusters at a price level = likely support/resistance magnet."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "inst_id": {"type": "string", "description": "e.g. BTC-USDT-SWAP"},
                    "limit": {"type": "integer", "description": "Number of events (max 20)", "default": 10},
                },
                "required": ["inst_id"],
            },
        ),
        Tool(
            name="get_pending_algos",
            description=(
                "List all active OCO (stop-loss + take-profit) algo orders for an instrument. "
                "Returns algoId, sl_trigger_px, tp_trigger_px, sz. Used before cancelling."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "inst_id": {"type": "string", "description": "e.g. BTC-USDT-SWAP"},
                },
                "required": ["inst_id"],
            },
        ),
        Tool(
            name="cancel_pending_algos",
            description=(
                "Cancel all active OCO algo orders for an instrument. "
                "Use before re-placing modified stop/TP (e.g., after moving stop to breakeven). "
                "Returns list of cancelled algoIds."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "inst_id": {"type": "string", "description": "e.g. BTC-USDT-SWAP"},
                },
                "required": ["inst_id"],
            },
        ),
        Tool(
            name="get_crypto_news",
            description=(
                "Fetch recent news headlines for a crypto asset from CryptoCompare. "
                "Returns titles, source, sentiment label, and publish time. "
                "Use this to gauge market sentiment and upcoming catalysts before trading. "
                "symbol examples: BTC, ETH, DOGE, SOL, PEPE"
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Base asset symbol e.g. BTC, DOGE, SOL"},
                    "limit": {"type": "integer", "description": "Number of headlines (max 20)", "default": 8},
                },
                "required": ["symbol"],
            },
        ),
    ]


@server.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    if not _OKX_AVAILABLE:
        return [TextContent(type="text", text='{"error": "python-okx not installed"}')]

    for attempt in range(3):
        try:
            result = await asyncio.to_thread(_dispatch, name, arguments)
            return [TextContent(type="text", text=_json(result))]
        except OSError as e:
            # WinError 10035 = WSAEWOULDBLOCK — transient Windows socket stall
            if getattr(e, "winerror", None) == 10035 and attempt < 2:
                await asyncio.sleep(1.0 * (attempt + 1))
                continue
            logger.error(f"Tool {name} failed: {e}")
            return [TextContent(type="text", text=_json({"error": str(e)}))]
        except Exception as e:
            logger.error(f"Tool {name} failed: {e}")
            return [TextContent(type="text", text=_json({"error": str(e)}))]


# ---------------------------------------------------------------------------
# Synchronous dispatch (called via asyncio.to_thread)
# ---------------------------------------------------------------------------

def _dispatch(name: str, args: dict) -> Any:
    if name == "get_ticker":
        return _get_ticker(args["inst_id"])
    if name in ("get_candles", "get_kline", "get_ohlcv"):
        # Accept common hallucinated aliases for get_candles
        bar = args.get("bar") or args.get("bar_size") or args.get("interval") or "1H"
        limit = int(args.get("limit", 100))
        return _get_candles(args["inst_id"], bar, limit)
    if name == "get_orderbook":
        return _get_orderbook(args["inst_id"], args.get("depth", 10))
    if name == "get_funding_rate":
        return _get_funding_rate(args["inst_id"])
    if name == "get_open_interest":
        return _get_open_interest(args["inst_id"])
    if name == "get_account":
        return _get_account()
    if name == "list_positions":
        return _list_positions()
    if name == "create_order":
        return _create_order(args)
    if name == "get_fills":
        return _get_fills(args.get("inst_id"), args.get("limit", 100))
    if name == "get_instruments":
        return _get_instruments(args["inst_id"])
    if name == "get_market_tickers":
        return _get_market_tickers(args.get("inst_type", "SWAP"))
    if name == "get_crypto_news":
        return _get_crypto_news(args["symbol"], args.get("limit", 8))
    if name == "place_algo_order":
        return _place_algo_order(args)
    if name == "get_liquidation_orders":
        return _get_liquidation_orders(args["inst_id"], args.get("limit", 10))
    if name == "get_pending_algos":
        return _get_pending_algos(args["inst_id"])
    if name == "cancel_pending_algos":
        return _cancel_pending_algos(args["inst_id"])
    raise ValueError(f"Unknown tool: {name}")


def _get_ticker(inst_id: str) -> dict:
    r = _ok(marketAPI.get_ticker(instId=inst_id))
    d = r["data"][0]
    return {
        "inst_id": d["instId"],
        "last": float(d["last"]),
        "bid": float(d["bidPx"]) if d.get("bidPx") else None,
        "ask": float(d["askPx"]) if d.get("askPx") else None,
        "open_24h": float(d["open24h"]) if d.get("open24h") else None,
        "high_24h": float(d["high24h"]) if d.get("high24h") else None,
        "low_24h": float(d["low24h"]) if d.get("low24h") else None,
        "vol_24h_usdt": float(d["volCcy24h"]) if d.get("volCcy24h") else None,
        "vol_24h_contracts": float(d["vol24h"]) if d.get("vol24h") else None,
        "change_24h_pct": (
            round((float(d["last"]) - float(d["open24h"])) / float(d["open24h"]) * 100, 3)
            if d.get("open24h") and float(d.get("open24h", 0)) > 0 else None
        ),
        "oi_contracts": float(d["oiCcy"]) if d.get("oiCcy") else None,
        "ts": d.get("ts"),
    }


def _get_candles(inst_id: str, bar: str, limit: int) -> list[dict]:
    r = _ok(marketAPI.get_candlesticks(instId=inst_id, bar=bar, limit=str(min(limit, 300))))
    candles = []
    for row in r["data"]:
        # OKX candle format: [ts, open, high, low, close, vol, volCcy, volCcyQuote, confirm]
        candles.append({
            "ts": row[0],
            "open": float(row[1]),
            "high": float(row[2]),
            "low": float(row[3]),
            "close": float(row[4]),
            "volume": float(row[5]),        # contracts — key matches technical_expert.parse_candles
            "vol_contracts": float(row[5]), # kept for backward compatibility
            "vol_usdt": float(row[7]) if len(row) > 7 else None,
        })
    return candles


def _get_orderbook(inst_id: str, depth: int) -> dict:
    r = _ok(marketAPI.get_orderbook(instId=inst_id, sz=str(min(depth, 20))))
    d = r["data"][0]
    return {
        "inst_id": inst_id,
        "bids": [[float(p), float(s)] for p, s, *_ in d["bids"][:depth]],
        "asks": [[float(p), float(s)] for p, s, *_ in d["asks"][:depth]],
        "ts": d.get("ts"),
    }


def _get_funding_rate(inst_id: str) -> dict:
    r = _ok(publicAPI.get_funding_rate(instId=inst_id))
    d = r["data"][0]
    rate = float(d["fundingRate"])
    next_rate = float(d.get("nextFundingRate", 0) or 0)
    return {
        "inst_id": inst_id,
        "funding_rate": rate,
        "funding_rate_pct": round(rate * 100, 6),
        "next_funding_rate": next_rate,
        "next_funding_rate_pct": round(next_rate * 100, 6),
        "funding_time": d.get("fundingTime"),
        "signal": (
            "bearish_extreme" if rate > 0.001 else    # longs paying heavily → crowded long → contrarian SELL
            "bullish_extreme" if rate < -0.0005 else  # shorts paying heavily → crowded short → contrarian BUY
            "bearish_elevated" if rate > 0.0005 else  # moderate long bias, slight caution for new longs
            "bearish_mild" if rate > 0.0002 else      # mild long bias, watch closely
            "neutral"
        ),
        "interpretation": (
            "BEARISH EXTREME: Longs paying very high premium — market is crowded long. "
            "Contrarian SELL signal. Avoid new longs."
            if rate > 0.001 else
            "BULLISH EXTREME: Shorts paying premium — market is crowded short. "
            "Contrarian BUY signal."
            if rate < -0.0005 else
            "BEARISH ELEVATED: Moderate positive funding — some long crowding. "
            "Be cautious with new long entries."
            if rate > 0.0005 else
            "Funding near zero — no strong crowding signal."
        ),
    }


def _get_open_interest(inst_id: str) -> dict:
    r = _ok(publicAPI.get_open_interest(instType="SWAP", instId=inst_id))
    d = r["data"][0]
    return {
        "inst_id": inst_id,
        "oi_contracts": float(d["oi"]),
        "oi_usdt": float(d["oiCcy"]) if d.get("oiCcy") else None,
        "ts": d.get("ts"),
    }


def _get_account() -> dict:
    # Validate account mode supports derivatives before anything else.
    # acctLv: 1=Simple (spot-only), 2=Single-currency margin, 3=Multi-currency margin, 4=Portfolio margin
    # Perpetual swaps require acctLv >= 2.
    try:
        cfg_r = accountAPI.get_account_config()
        if isinstance(cfg_r, dict) and cfg_r.get("code") == "0":
            acct_lv = int((cfg_r.get("data") or [{}])[0].get("acctLv", 0))
            if acct_lv == 1:
                logger.error(
                    "OKX account is in Simple mode (acctLv=1). Perpetual swaps require "
                    "Multi-currency margin mode. Go to OKX → Account → Account Mode and switch "
                    "to 'Multi-currency margin'. All trade orders will fail until this is changed."
                )
    except Exception:
        pass  # Config check is best-effort; don't block account balance fetch

    r = _ok(accountAPI.get_account_balance())
    d = r["data"][0]
    details = d.get("details", [])
    usdt = next((x for x in details if x.get("ccy") == "USDT"), {})
    total_eq = float(d.get("totalEq", 0))
    # adjEq is OKX's risk-adjusted equity (excludes illiquid unrealized PnL).
    # Prefer it for position sizing; fall back to totalEq if unavailable.
    adj_eq = float(d.get("adjEq", 0) or total_eq)
    return {
        "total_equity_usdt": total_eq,
        "adj_equity_usdt": adj_eq,          # use this for Kelly sizing
        "available_equity_usdt": float(usdt.get("availEq", 0) or usdt.get("availBal", 0)),
        "unrealized_pnl_usdt": float(d.get("upl", 0) or 0),
        "margin_ratio": float(d.get("mgnRatio", 0) or 0),
        "currencies": [
            {
                "ccy": x.get("ccy"),
                "equity": float(x.get("eq", 0)),
                "available": float(x.get("availEq", 0) or x.get("availBal", 0)),
                "unrealized_pnl": float(x.get("upl", 0) or 0),
            }
            for x in details
            if float(x.get("eq", 0)) > 0
        ],
    }


def _list_positions() -> list[dict]:
    r = _ok(accountAPI.get_positions())
    positions = []
    for p in r["data"]:
        positions.append({
            "inst_id": p["instId"],
            "side": p.get("posSide", "net"),
            "size_contracts": float(p.get("pos", 0)),
            "notional_usdt": float(p.get("notionalUsd", 0) or 0),
            "entry_price": float(p.get("avgPx", 0) or 0),
            "mark_price": float(p.get("markPx", 0) or 0),
            "unrealized_pnl": float(p.get("upl", 0) or 0),
            "unrealized_pnl_pct": float(p.get("uplRatio", 0) or 0) * 100,
            "liquidation_price": float(p.get("liqPx", 0) or 0),
            "leverage": float(p.get("lever", 1) or 1),
            "margin_mode": p.get("mgnMode", "cross"),
        })
    return positions


def _set_leverage(inst_id: str, lever: int, mgn_mode: str) -> None:
    """Set leverage for an instrument. Best-effort — logs warning on failure, never throws."""
    try:
        r = accountAPI.set_leverage(instId=inst_id, lever=str(lever), mgnMode=mgn_mode)
        if isinstance(r, dict) and r.get("code") != "0":
            logger.warning(f"[{inst_id}] set_leverage({lever}x, {mgn_mode}) failed: {r.get('msg')}")
        else:
            logger.debug(f"[{inst_id}] Leverage set to {lever}x ({mgn_mode})")
    except Exception as e:
        logger.warning(f"[{inst_id}] set_leverage error: {e}")


def _create_order(args: dict) -> dict:
    inst_id = args["inst_id"]
    side = args["side"]
    order_type = args.get("order_type", "market")
    td_mode = args.get("td_mode", "isolated")
    reduce_only = args.get("reduce_only", False)
    lever = int(args.get("lever", 1))

    # Enforce leverage before placing — OKX isolated default can be 10-20x per instrument.
    if td_mode in ("isolated", "cross") and inst_id.endswith("-SWAP"):
        _set_leverage(inst_id, lever, td_mode)

    # Allow passing sz_contracts directly (for precise SELL_ALL closes) or compute from notional
    notional_usdt = 0.0   # ensure always defined — avoids UnboundLocalError in return dict
    if "sz_contracts" in args:
        sz = float(args["sz_contracts"])
    else:
        notional_usdt = float(args["notional_usdt"])
        price = float(args["price"])
        sz = _compute_sz(inst_id, notional_usdt, price)
    if sz <= 0:
        return {"error": f"Computed order size is 0 for {inst_id}"}

    order_args = {
        "instId": inst_id,
        "tdMode": td_mode,
        "side": side,
        "ordType": order_type,
        "sz": str(sz),
    }

    if order_type == "limit":
        limit_price = args.get("limit_price")
        if not limit_price:
            return {"error": "limit_price is required for limit orders"}
        order_args["px"] = str(limit_price)

    if reduce_only:
        order_args["reduceOnly"] = "true"

    # Do NOT use _ok() here — OKX returns top-level code "1" for order failures,
    # but the specific reason is in data[0].sCode / data[0].sMsg. _ok() would throw
    # before we can read it, producing the unhelpful "All operations failed" message.
    r = tradeAPI.place_order(**order_args)
    if not isinstance(r, dict):
        return {"error": f"Unexpected response type from OKX: {type(r)}"}
    if r.get("code") != "0":
        d0 = (r.get("data") or [{}])[0]
        s_code = d0.get("sCode") or r.get("code")
        s_msg = d0.get("sMsg") or r.get("msg")
        logger.error(f"[{inst_id}] place_order failed: sCode={s_code}, sMsg={s_msg} | args={order_args}")
        return {"error": f"OKX error {s_code}: {s_msg}"}
    d = r["data"][0]
    return {
        "order_id": d.get("ordId"),
        "client_order_id": d.get("clOrdId"),
        "inst_id": inst_id,
        "side": side,
        "order_type": order_type,
        "sz": sz,
        "notional_usdt": notional_usdt,
        "status": d.get("sCode"),
        "msg": d.get("sMsg"),
    }


def _get_fills(inst_id: str | None, limit: int) -> list[dict]:
    kwargs = {"limit": str(min(limit, 100))}
    if inst_id:
        kwargs["instId"] = inst_id
    # Restrict to fills from the last 6 hours to prevent misattributing old fills
    kwargs["begin"] = str(int((time.time() - 6 * 3600) * 1000))
    r = _ok(tradeAPI.get_fills(**kwargs))
    return [
        {
            "bill_id": f.get("billId"),
            "inst_id": f.get("instId"),
            "order_id": f.get("ordId"),
            "side": f.get("side"),
            "fill_price": float(f.get("fillPx", 0) or 0),
            "fill_sz": float(f.get("fillSz", 0) or 0),
            "fee": float(f.get("fee", 0) or 0),
            "fee_ccy": f.get("feeCcy"),
            "ts": f.get("ts"),
        }
        for f in r["data"]
    ]


def _get_instruments(inst_id: str) -> dict:
    inst_type = "SWAP" if inst_id.endswith("-SWAP") else "SPOT"
    r = _ok(publicAPI.get_instruments(instType=inst_type, instId=inst_id))
    if not r["data"]:
        return {"error": f"Instrument {inst_id} not found"}
    d = r["data"][0]
    return {
        "inst_id": d["instId"],
        "inst_type": d["instType"],
        "ct_val": float(d.get("ctVal", 1) or 1),
        "ct_mult": float(d.get("ctMult", 1) or 1),
        "ct_val_ccy": d.get("ctValCcy", "USD"),
        "min_sz": float(d.get("minSz", 1) or 1),
        "lot_sz": float(d.get("lotSz", 1) or 1),
        "tick_sz": float(d.get("tickSz", 0.01) or 0.01),
        "settle_ccy": d.get("settleCcy", "USDT"),
    }


def _place_algo_order(args: dict) -> dict:
    """Place an OCO algo order (stop-loss + take-profit) that parks off-book until triggered.

    Accepts either:
      - sz_contracts: direct contract quantity (use when re-placing for an existing position)
      - notional_usdt + price: compute sz via _compute_sz (use at initial entry)
    """
    inst_id       = args["inst_id"]
    side          = args.get("side", "sell")
    sl_trigger_px = float(args["sl_trigger_px"])
    tp_trigger_px = float(args["tp_trigger_px"])
    td_mode       = args.get("td_mode", "isolated")

    if "sz_contracts" in args:
        sz = float(args["sz_contracts"]) if args["sz_contracts"] is not None else 0.0
    else:
        if "notional_usdt" not in args or "price" not in args:
            return {"error": "Must provide either sz_contracts or both notional_usdt and price"}
        notional_usdt = float(args["notional_usdt"])
        price         = float(args["price"])
        sz = _compute_sz(inst_id, notional_usdt, price)

    if sz <= 0:
        return {"error": f"Computed/provided size 0 for {inst_id}"}

    r = tradeAPI.place_algo_order(
        instId=inst_id,
        tdMode=td_mode,
        side=side,
        ordType="oco",
        sz=str(sz),
        tpTriggerPx=str(tp_trigger_px),
        tpOrdPx="-1",       # -1 = market order when TP triggers
        slTriggerPx=str(sl_trigger_px),
        slOrdPx="-1",       # -1 = market order when SL triggers
        reduceOnly="true",
    )
    if not isinstance(r, dict) or r.get("code") != "0":
        d0 = (r.get("data") or [{}])[0] if isinstance(r, dict) else {}
        s_code = d0.get("sCode") or (r.get("code") if isinstance(r, dict) else "?")
        s_msg = d0.get("sMsg") or (r.get("msg") if isinstance(r, dict) else str(r))
        logger.error(f"[{inst_id}] place_algo_order failed: sCode={s_code}, sMsg={s_msg}")
        return {"error": f"OKX algo error {s_code}: {s_msg}"}
    d = r["data"][0]
    return {
        "algo_id": d.get("algoId"),
        "inst_id": inst_id,
        "sl_trigger_px": sl_trigger_px,
        "tp_trigger_px": tp_trigger_px,
        "sz": sz,
        "status": d.get("sCode"),
        "msg": d.get("sMsg"),
    }


def _get_liquidation_orders(inst_id: str, limit: int = 10) -> list[dict]:
    """
    Fetch recent large liquidation orders from OKX public API (no auth needed).
    Large liquidations at a price = forced exits that create support/resistance.
    """
    import urllib.request as _req
    inst_family = inst_id.replace("-SWAP", "")  # BTC-USDT-SWAP → BTC-USDT
    url = (
        f"https://www.okx.com/api/v5/public/liquidation-orders"
        f"?instType=SWAP&instFamily={inst_family}&state=filled&limit={min(limit, 20)}"
    )
    try:
        req = _req.Request(url, headers={"User-Agent": "Cynosure/1.0"})
        with _req.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode())
        if data.get("code") != "0":
            return []
        events = []
        for item in data.get("data", []):
            for d in item.get("details", []):
                events.append({
                    "ts": int(item.get("ts", 0)),
                    "side": d.get("side", ""),          # "buy" = short liquidated, "sell" = long liquidated
                    "bk_price": float(d.get("bkPx", 0) or 0),   # bankruptcy price
                    "size": float(d.get("sz", 0) or 0),
                    "ccy": d.get("ccy", ""),
                })
        return events[:limit]
    except Exception as e:
        logger.warning(f"[{inst_id}] Liquidation orders fetch failed: {e}")
        return []


def _get_pending_algos(inst_id: str) -> list[dict]:
    """Get all pending OCO algo orders for an instrument."""
    try:
        r = tradeAPI.order_algos_list(ordType="oco", instId=inst_id)
        if not isinstance(r, dict) or r.get("code") != "0":
            return []
        return [
            {
                "algo_id": d.get("algoId"),
                "inst_id": d.get("instId"),
                "sl_trigger_px": float(d.get("slTriggerPx", 0) or 0),
                "tp_trigger_px": float(d.get("tpTriggerPx", 0) or 0),
                "sz": float(d.get("sz", 0) or 0),
                "state": d.get("state"),
            }
            for d in r.get("data", [])
            if d.get("state") in ("live", "partially_effective")
        ]
    except Exception as e:
        logger.warning(f"[{inst_id}] get_pending_algos failed: {e}")
        return []


def _cancel_pending_algos(inst_id: str) -> dict:
    """Cancel all active OCO algo orders for an instrument. Returns list of cancelled algoIds."""
    pending = _get_pending_algos(inst_id)
    if not pending:
        return {"cancelled": [], "message": "No pending algo orders found."}

    cancel_list = [{"algoId": a["algo_id"], "instId": inst_id} for a in pending if a.get("algo_id")]
    if not cancel_list:
        return {"cancelled": [], "message": "No valid algoIds found."}

    try:
        # cancel_algo_order takes a list of {algoId, instId} dicts
        r = tradeAPI.cancel_algo_order(cancel_list)
        if not isinstance(r, dict) or r.get("code") != "0":
            d0 = (r.get("data") or [{}])[0] if isinstance(r, dict) else {}
            return {"error": f"Cancel failed: {d0.get('sMsg') or r.get('msg', 'unknown')}"}
        cancelled_ids = [d.get("algoId") for d in r.get("data", []) if d.get("sCode") == "0"]
        logger.info(f"[{inst_id}] Cancelled {len(cancelled_ids)} algo orders: {cancelled_ids}")
        return {"cancelled": cancelled_ids, "count": len(cancelled_ids)}
    except Exception as e:
        logger.warning(f"[{inst_id}] cancel_pending_algos failed: {e}")
        return {"error": str(e)}


def _get_crypto_news(symbol: str, limit: int = 10) -> list[dict]:
    """
    Fetch recent crypto news headlines from CryptoCompare (free, no API key required).
    symbol: base asset e.g. 'BTC', 'DOGE', 'SOL'
    Returns list of {title, url, published_on, source}.
    """
    import urllib.request
    import urllib.parse
    url = (
        f"https://min-api.cryptocompare.com/data/v2/news/"
        f"?categories={urllib.parse.quote(symbol)}"
        f"&excludeCategories=Sponsored"
        f"&limit={min(limit, 20)}"
        f"&extraParams=Cynosure"
    )
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Cynosure/1.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode())
        articles = data.get("Data") or []
        return [
            {
                "title": a.get("title", ""),
                "source": a.get("source_info", {}).get("name", ""),
                "url": a.get("url", ""),
                "sentiment": a.get("sentiment", ""),
                "published_on": a.get("published_on", 0),
            }
            for a in articles[:limit]
            if a.get("title")
        ]
    except Exception as e:
        logger.warning(f"CryptoCompare news fetch failed for {symbol}: {e}")
        return []


def _get_market_tickers(inst_type: str) -> list[dict]:
    r = _ok(marketAPI.get_tickers(instType=inst_type))
    tickers = []
    for d in r["data"]:
        vol = float(d.get("volCcy24h", 0) or 0)
        last = float(d.get("last", 0) or 0)
        open_24h = float(d.get("open24h", 0) or 0)
        tickers.append({
            "inst_id": d["instId"],
            "last": last,
            "vol_24h_usdt": vol,
            "change_24h_pct": (
                round((last - open_24h) / open_24h * 100, 3)
                if open_24h > 0 else 0.0
            ),
        })
    # Sort by 24h USDT volume descending
    tickers.sort(key=lambda x: x["vol_24h_usdt"], reverse=True)
    return tickers[:50]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# (inst_id → (fetched_at_unix, spec_dict)) — TTL=1h to catch OKX spec changes
_instrument_cache: dict[str, tuple[float, dict]] = {}
_SPEC_TTL = 3600.0


def _compute_sz(inst_id: str, notional_usdt: float, price: float) -> float:
    """Convert a USDT notional to OKX contract quantity."""
    if price <= 0:
        return 0.0

    if inst_id.endswith("-SWAP"):
        # Perpetual swap — size is in contracts
        cached = _instrument_cache.get(inst_id)
        if cached is None or time.time() - cached[0] > _SPEC_TTL:
            try:
                spec = _get_instruments(inst_id)
                _instrument_cache[inst_id] = (time.time(), spec)
            except Exception as e:
                # Do NOT use a hardcoded fallback — wrong ctVal causes catastrophic sizing.
                # Return 0 to force a safe "order too small" rejection upstream.
                logger.error(f"Cannot determine contract spec for {inst_id}: {e}. Refusing to size order.")
                return 0.0
        else:
            spec = cached[1]

        ct_val = spec.get("ct_val", 0.01)    # value per contract in base currency
        ct_mult = spec.get("ct_mult", 1.0)   # contract multiplier (often 1, but not always)
        # Correct formula: notional_usdt = sz * ct_val * ct_mult * price
        raw_sz = notional_usdt / (ct_val * ct_mult * price)
        lot_sz = spec.get("lot_sz", 1)
        min_sz = spec.get("min_sz", 1)
        sz = math.floor(raw_sz / lot_sz) * lot_sz
        if sz < min_sz:
            # Clamp up to min_sz only if the overshoot is ≤50% of requested notional.
            # A 50% overshoot (e.g. want $4 but min contract = $5) is acceptable rounding.
            # A 10x overshoot (e.g. want $3 but min contract = $80) is a reject.
            min_notional = min_sz * ct_val * ct_mult * price
            overshoot = (min_notional - notional_usdt) / notional_usdt
            if overshoot <= 0.50:
                logger.info(
                    f"[{inst_id}] Clamping to min_sz={min_sz} "
                    f"(requested ${notional_usdt:.2f}, min contract ~${min_notional:.2f}, "
                    f"overshoot={overshoot:.0%})"
                )
                return min_sz
            logger.error(
                f"[{inst_id}] Notional ${notional_usdt:.2f} too small for min contract "
                f"~${min_notional:.2f} (overshoot={overshoot:.0%}). Order rejected."
            )
            return 0.0
        return sz
    else:
        # Spot — size is in base currency
        raw_sz = notional_usdt / price
        return round(raw_sz, 6)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

async def main():
    async with stdio_server() as (read_stream, write_stream):
        from mcp.server import NotificationOptions
        from mcp.server.models import InitializationOptions
        await server.run(
            read_stream,
            write_stream,
            InitializationOptions(
                server_name="okx",
                server_version="1.0.0",
                capabilities=server.get_capabilities(
                    notification_options=NotificationOptions(),
                    experimental_capabilities={},
                ),
            ),
        )


if __name__ == "__main__":
    asyncio.run(main())
