"""
Cynosure Executor — OKX order execution helpers.

Includes:
  - refresh_portfolio:         Fetch account equity + open positions from OKX
  - execute_trade:             Entry/exit order placement with OCO stop+TP
  - get_current_price:         Bid/ask/mid price fetch
  - get_position_contracts:    Contract count for an open position
  - safe_call_tool:            Tool call with error absorption
"""

import asyncio
import logging
from datetime import datetime, timezone
from typing import Callable, Awaitable, Optional

import db
from utils import parse_json as _parse_json
from risk.rules import TradeProposal
from storage.memory import Memory, append_trade_log

logger = logging.getLogger("cynosure.agent")


async def get_current_price(
    inst_id: str,
    constellation,
    side: str = "mid",
) -> float:
    """
    Fetch current price. Use side='buy' to get ask (realistic BUY fill),
    side='sell' to get bid (realistic SELL fill), or 'mid' for the midpoint.
    Using the correct side prevents stop/TP levels being calculated from
    a price that's off by the full spread.
    """
    try:
        raw = await constellation.call_tool("okx__get_ticker", {"inst_id": inst_id})
        data = _parse_json(raw)
        ask = float(data.get("ask") or 0)
        bid = float(data.get("bid") or 0)
        last = float(data.get("last", 0) or 0)
        if side == "buy" and ask:
            return ask
        if side == "sell" and bid:
            return bid
        if ask and bid:
            return (ask + bid) / 2
        return last
    except Exception as e:
        logger.error(f"Could not get price for {inst_id}: {e}")
        return 0.0


async def get_position_contracts(
    inst_id: str,
    constellation,
) -> float:
    """Get the exact contract count of an open position for precise SELL_ALL sizing."""
    try:
        raw = await constellation.call_tool("okx__list_positions", {})
        positions = _parse_json(raw)
        if isinstance(positions, list):
            for p in positions:
                if p.get("inst_id") == inst_id:
                    return abs(float(p.get("size_contracts", 0) or 0))
    except Exception as e:
        logger.warning(f"Could not get position contracts for {inst_id}: {e}")
    return 0.0


async def safe_call_tool(
    tool_name: str,
    args: dict,
    constellation,
) -> dict:
    try:
        raw = await constellation.call_tool(tool_name, args)
        return _parse_json(raw)
    except Exception:
        return {}


async def execute_trade(
    inst_id: str,
    proposal: TradeProposal,
    current_price: float,
    portfolio: dict,
    position_meta: dict,       # mutated in-place (adds entry on BUY, removes on SELL)
    trail_high: dict,          # mutated in-place
    last_sold: dict,           # mutated in-place
    risk,
    config,
    constellation,
    memory: Memory,
    notify_fn: Callable[[str], Awaitable[None]],
    refresh_portfolio_fn: Callable,  # async fn() -> dict
) -> int:
    """
    Submit order to OKX MCP.

    For SELL_ALL: reads position size from the already-fetched portfolio dict
    to avoid a redundant OKX API call.

    For BUY with stop/TP: submits three orders (entry + stop + target).
    Order IDs are stored in the trade record for future cancellation.
    """
    action_side = "buy" if proposal.action == "BUY" else "sell"
    td_mode = "isolated" if inst_id.endswith("-SWAP") else "cash"

    # SAFETY: a zero/negative price produces incorrect stop/TP levels ($0 trigger).
    # Refuse to place any order if the price feed failed.
    if proposal.action != "SELL_ALL" and current_price <= 0:
        logger.error(f"[{inst_id}] ABORTED | price={current_price} invalid")
        await notify_fn(
            f"[ORDER ABORTED] {inst_id}\n"
            f"Reason: price feed returned {current_price} — cannot calculate stop/TP safely.\n"
            f"Action was: {proposal.action} ${proposal.notional}"
        )
        return -1

    notional_label = f"${proposal.notional:.2f}" if proposal.notional else "close all"
    logger.info(
        f"[{inst_id}] EXEC {proposal.action}"
        f" | {notional_label} @ {proposal.order_type}"
    )

    result = {}

    if proposal.action == "SELL_ALL":
        # Cancel any pending OCO (stop-loss + take-profit algo orders) first.
        # Without this, OKX may attempt to fill the OCO on a now-closed position,
        # causing orphaned orders or rejection errors.
        await safe_call_tool("okx__cancel_pending_algos", {"inst_id": inst_id}, constellation)

        # Use already-fetched portfolio dict to avoid a redundant okx__list_positions call.
        # Fall back to a live fetch only if the portfolio dict is missing.
        pos_data = (portfolio or {}).get("positions", {}).get(inst_id, {})
        actual_sz = abs(float(pos_data.get("size_contracts", 0) or 0))
        if actual_sz <= 0:
            actual_sz = await get_position_contracts(inst_id, constellation)
        if actual_sz <= 0:
            logger.warning(f"[{inst_id}] SELL_ALL skip | no position")
            return -1
        raw = await constellation.call_tool("okx__create_order", {
            "inst_id": inst_id,
            "side": "sell",
            "order_type": "market",
            "sz_contracts": actual_sz,
            "td_mode": td_mode,
            "reduce_only": True,
        })
        result = _parse_json(raw)
        if not result.get("order_id"):
            err = result.get("error") or f"OKX returned no order_id (raw={str(raw)[:120]})"
            logger.error(f"[{inst_id}] SELL_ALL failed | {err}")
            return -1

    elif proposal.action == "BUY" and proposal.notional and proposal.notional >= 1.0:
        stop_pct = proposal.stop_loss_pct if proposal.stop_loss_pct > 0 else 3.0
        tp_pct = proposal.take_profit_pct if proposal.take_profit_pct > 0 else 8.0

        # Entry order
        entry_raw = await constellation.call_tool("okx__create_order", {
            "inst_id": inst_id,
            "side": "buy",
            "order_type": "market",
            "notional_usdt": round(proposal.notional, 2),
            "price": current_price,
            "td_mode": td_mode,
            "lever": config.trading.default_leverage,
        })
        entry_result = _parse_json(entry_raw)

        if entry_result.get("error"):
            logger.error(f"[{inst_id}] Entry order failed: {entry_result['error']}")
            return -1

        stop_price = round(current_price * (1 - stop_pct / 100), 6)
        target_price = round(current_price * (1 + tp_pct / 100), 6)

        # Use an OCO algo order (parks off-book until triggered) — NOT plain limit orders.
        # Plain limit sell orders below market fill immediately; algo orders do not.
        algo_raw = await constellation.call_tool("okx__place_algo_order", {
            "inst_id": inst_id,
            "side": "sell",
            "notional_usdt": round(proposal.notional, 2),
            "price": current_price,
            "sl_trigger_px": stop_price,
            "tp_trigger_px": target_price,
            "td_mode": td_mode,
        })
        algo_result = _parse_json(algo_raw)

        if algo_result.get("error"):
            logger.error(
                f"[{inst_id}] OCO failed | {algo_result['error']} | UNPROTECTED"
            )
            await notify_fn(
                f"[CRITICAL] Stop-loss ORDER FAILED\n"
                f"{inst_id} position is UNPROTECTED\n"
                f"Entry price: ${current_price}\n"
                f"Expected stop: ${round(current_price * (1 - stop_pct / 100), 6)} (-{stop_pct}%)\n"
                f"Expected TP:   ${round(current_price * (1 + tp_pct / 100), 6)} (+{tp_pct}%)\n"
                f"Error: {algo_result['error']}\n"
                f"MANUAL STOP REQUIRED IMMEDIATELY on OKX."
            )
            # Continue — entry succeeded; log the risk rather than abandoning the trade record.
        else:
            logger.info(
                f"[{inst_id}] entry done | OCO {algo_result.get('algo_id')}"
                f" | SL=${stop_price} (-{stop_pct}%) | TP=${target_price} (+{tp_pct}%)"
            )

        result = {
            "entry": entry_result,
            "algo_order": algo_result,
            "algo_id": algo_result.get("algo_id") if isinstance(algo_result, dict) else None,
            "stop_price": stop_price,
            "target_price": target_price,
        }
        # Store position meta for breakeven migration in position monitor.
        # Persisted to DB so a restart doesn't lose the state.
        position_meta[inst_id] = {
            "entry_price": current_price,
            "tp_price": target_price,
            "stop_pct": stop_pct,
            "tp_pct": tp_pct,
            "notional": round(proposal.notional, 2),
            "sz_contracts": algo_result.get("sz", 0),  # canonical size for OCO re-places
            "breakeven_done": False,
            "opened_at": datetime.now(timezone.utc).timestamp(),
        }
        db.save_position_meta(inst_id, position_meta[inst_id], trail_high=current_price)

    elif proposal.action == "SELL":
        # Always close the entire position — partial closes leave an unprotected
        # remainder (no new OCO) and corrupt position_meta tracking.
        await safe_call_tool("okx__cancel_pending_algos", {"inst_id": inst_id}, constellation)
        pos_data = (portfolio or {}).get("positions", {}).get(inst_id, {})
        actual_sz = abs(float(pos_data.get("size_contracts", 0) or 0))
        if actual_sz <= 0:
            actual_sz = await get_position_contracts(inst_id, constellation)
        if actual_sz <= 0:
            logger.warning(f"[{inst_id}] SELL skip | no position")
            return -1
        raw = await constellation.call_tool("okx__create_order", {
            "inst_id": inst_id,
            "side": "sell",
            "order_type": "market",
            "sz_contracts": actual_sz,
            "td_mode": td_mode,
            "reduce_only": True,
        })
        result = _parse_json(raw)
        if not result.get("order_id"):
            err = result.get("error") or f"OKX returned no order_id (raw={str(raw)[:120]})"
            logger.error(f"[{inst_id}] SELL failed | {err}")
            return -1
    else:
        logger.warning(f"[{inst_id}] No valid order path for action={proposal.action} notional={proposal.notional}")
        return -1

    if isinstance(result, dict) and result.get("error"):
        logger.error(f"[{inst_id}] Order failed: {result['error']}")
        return -1

    risk.record_trade()

    # Clean up position state when a sell order succeeds
    if proposal.action in ("SELL", "SELL_ALL"):
        position_meta.pop(inst_id, None)
        trail_high.pop(inst_id, None)
        db.delete_position_meta(inst_id)
        last_sold[inst_id] = datetime.now(timezone.utc).timestamp()
        db.save_last_sold(inst_id, last_sold[inst_id])
        # Wait for OKX to settle margin before next portfolio refresh.
        # Retry up to 3 times (3s apart) until available cash increases.
        pre_cash = (portfolio or {}).get("cash", 0.0)
        for _attempt in range(3):
            await asyncio.sleep(3)
            fresh = await refresh_portfolio_fn()
            if fresh.get("cash", 0) > pre_cash + 0.5:
                portfolio = fresh
                break
            logger.debug(f"[{inst_id}] Cash still ${fresh.get('cash',0):.2f} — waiting for settlement...")
        else:
            portfolio = await refresh_portfolio_fn()

    trade_record = {
        "ticker": inst_id,
        "action": proposal.action,
        "notional": proposal.notional,
        "quantity": proposal.quantity,
        "price_at_decision": current_price,
        "confidence": proposal.confidence,
        "signals_aligned": proposal.signals_aligned,
        "reasoning": proposal.reasoning,
        "order_result": result,
    }
    trade_id = memory.record_trade(trade_record)
    append_trade_log(config.logging.trade_log, trade_record)
    logger.info(f"[{inst_id}] order submitted | id={trade_id}")

    flag = str(config.apis.get("okx", {}).get("flag", "1"))
    mode_label = "LIVE" if flag == "0" else "DEMO"
    if proposal.action == "BUY":
        stop_px = round(current_price * (1 - proposal.stop_loss_pct / 100), 6)
        tp_px = round(current_price * (1 + proposal.take_profit_pct / 100), 6)
        await notify_fn(
            f"[TRADE EXECUTED | {mode_label}]\n"
            f"BUY {inst_id}\n"
            f"Notional: ${proposal.notional:.2f} @ ${current_price}\n"
            f"Stop-loss: ${stop_px} (-{proposal.stop_loss_pct}%)\n"
            f"Take-profit: ${tp_px} (+{proposal.take_profit_pct}%)\n"
            f"Confidence: {proposal.confidence:.0%} | Signals: {proposal.signals_aligned}\n"
            f"Reason: {proposal.reasoning[:200]}"
        )
    elif proposal.action in ("SELL", "SELL_ALL"):
        notional_str = f"${proposal.notional:.2f}" if proposal.notional else "full position"
        await notify_fn(
            f"[TRADE EXECUTED | {mode_label}]\n"
            f"{proposal.action} {inst_id}\n"
            f"Notional: {notional_str} @ ${current_price}\n"
            f"Confidence: {proposal.confidence:.0%}\n"
            f"Reason: {proposal.reasoning[:200]}"
        )

    return trade_id


async def refresh_portfolio(constellation, memory, notify_fn) -> tuple[dict, float]:
    """
    Fetch current portfolio from OKX.
    Returns (portfolio_dict, margin_ratio).
    Falls back to cached memory portfolio on failure.
    """
    try:
        raw = await constellation.call_tool("okx__get_account", {})
        account = _parse_json(raw)

        if isinstance(account, dict) and account.get("error"):
            raise RuntimeError(f"OKX API error: {account['error']}")

        adj_eq   = float(account.get("adj_equity_usdt")       or 0)
        total_eq = float(account.get("total_equity_usdt")     or 0)
        avail_eq = float(account.get("available_equity_usdt") or 0)
        value    = adj_eq or total_eq
        margin_ratio = float(account.get("margin_ratio") or 0)

        if value == 0:
            logger.warning(
                "Portfolio value is $0.00 from OKX. "
                "If you have funds, they may be in the OKX Funding Account. "
                "Go to OKX → Assets → Transfer → move USDT to Unified Trading Account."
            )
            logger.debug(f"Raw account response: {account}")

        pos_raw  = await constellation.call_tool("okx__list_positions", {})
        pos_data = _parse_json(pos_raw)
        positions = {}
        if isinstance(pos_data, list):
            for p in pos_data:
                sym = p.get("inst_id", "")
                if sym:
                    positions[sym] = p

        pos_summary = ", ".join(
            f"{sym}({p.get('side','?')} ${float(p.get('notional_usdt',0) or 0):.2f})"
            for sym, p in positions.items()
        ) or "none"
        logger.info(f"Portfolio: total=${value:.2f} avail=${avail_eq:.2f} | positions: {pos_summary}")

        unrealized_pnl_usdt = sum(
            float(p.get("unrealized_pnl_usdt", 0) or 0) for p in positions.values()
        )
        portfolio = {
            "value": value,
            "cash": avail_eq,
            "positions": positions,
            "unrealized_pnl_usdt": unrealized_pnl_usdt,
        }
        db.upsert_positions(positions)
        return portfolio, margin_ratio

    except Exception as e:
        logger.error(f"Failed to refresh portfolio: {e}", exc_info=True)
        cached = memory.get_portfolio()
        if cached.get("value", 0) == 0:
            await notify_fn(
                f"⚠️ <b>Portfolio fetch failed</b>\n"
                f"Error: <code>{e}</code>\n\n"
                f"If your funds show $0.00, check:\n"
                f"1. OKX → Assets → Transfer USDT to <b>Unified Trading Account</b>\n"
                f"2. Verify API key has <b>Trade</b> permission enabled\n"
                f"3. Check logs for the full error"
            )
        return cached, 0.0
