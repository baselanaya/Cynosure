"""
Outcome Tracker — closes the learning loop by syncing realized P&L
from OKX back into SQLite trade records.

Flow:
  1. Fetch current OKX positions (what's still held)
  2. Get all open trades from DB
  3. For instruments no longer held → compute P&L from fill history
  4. Update vector memory for semantic learning
"""

import logging

import db
from utils import parse_json as _parse_json

logger = logging.getLogger("cynosure.outcome_tracker")


async def sync_outcomes(constellation, notify_fn=None) -> int:
    """
    Sync trade outcomes from OKX. Returns number of trades updated.
    Call this periodically.

    notify_fn: optional async callable for Telegram audit notifications.
    """
    open_trades = db.get_open_trades()
    if not open_trades:
        return 0

    held_instruments = await _get_held_instruments(constellation)
    fills = await _get_recent_fills(constellation)

    updated = 0
    for trade in open_trades:
        inst_id = trade["ticker"]
        trade_id = trade["id"]

        if inst_id in held_instruments:
            continue  # Still holding

        pnl_pct = _compute_pnl_from_fills(trade, fills)

        if pnl_pct is None:
            pnl_pct = 0.0
            logger.debug(f"[{inst_id}] Trade {trade_id}: closed but no fill match — marking 0%")

        db.update_trade_outcome(trade_id, pnl_pct)

        try:
            from storage import memory_vector
            memory_vector.update_outcome(inst_id, trade_id, pnl_pct)
        except Exception:
            pass

        sign = "+" if pnl_pct >= 0 else ""
        logger.info(f"[{inst_id}] Trade {trade_id} closed → P&L: {sign}{pnl_pct:.2f}%")

        # 6A: Telegram trade audit notification
        if notify_fn:
            try:
                outcome_label = "WIN" if pnl_pct > 0.01 else "LOSS"
                entry_price = float(trade.get("price_at_decision") or 0)
                price_str = f" | Entry: ${entry_price:.4f}" if entry_price > 0 else ""
                await notify_fn(
                    f"[CLOSED] {inst_id} {trade.get('action', '?')} → {outcome_label} | "
                    f"P&L: {sign}{pnl_pct:.2f}%{price_str}"
                )
            except Exception as e:
                logger.debug(f"Trade audit notify failed: {e}")

        updated += 1

    if updated:
        logger.info(f"Outcome sync: {updated} trade(s) marked closed.")
    return updated


async def _get_held_instruments(constellation) -> set[str]:
    """Return set of instrument IDs currently held in OKX."""
    try:
        raw = await constellation.call_tool("okx__list_positions", {})
        data = _parse_json(raw)
        if isinstance(data, list):
            return {
                p.get("inst_id", "")
                for p in data
                if p.get("inst_id") and abs(float(p.get("size_contracts", 0))) > 0
            }
    except Exception as e:
        logger.warning(f"Could not fetch OKX positions for outcome sync: {e}")
    return set()


async def _get_recent_fills(constellation) -> list[dict]:
    """Fetch recent fills from OKX for P&L matching."""
    try:
        raw = await constellation.call_tool("okx__get_fills", {"limit": 100})
        data = _parse_json(raw)
        if isinstance(data, list):
            return data
    except Exception as e:
        logger.debug(f"Could not fetch fills: {e}")
    return []


def _compute_pnl_from_fills(trade: dict, fills: list[dict]) -> float | None:
    """
    Match a closed trade to its fills and compute realized P&L % using VWAP.
    Multiple partial fills are volume-weighted to produce a single exit price.
    Returns None if no matching fill found.
    """
    inst_id = trade["ticker"]
    entry_price = float(trade.get("price_at_decision") or 0)
    if not entry_price:
        return None

    # Determine which fill side marks a close
    if trade["action"] == "BUY":
        close_side = "sell"
    elif trade["action"] in ("SELL", "SELL_ALL"):
        close_side = "buy"
    else:
        return None

    # Collect all matching fills and VWAP them
    total_qty = 0.0
    total_notional = 0.0
    for fill in fills:
        if fill.get("inst_id") != inst_id:
            continue
        if fill.get("side", "") != close_side:
            continue
        fill_price = float(fill.get("fill_price", 0) or 0)
        fill_qty = float(fill.get("fill_sz", fill.get("fill_size", fill.get("size", 0))) or 0)
        if fill_price <= 0 or fill_qty <= 0:
            continue
        total_qty += fill_qty
        total_notional += fill_price * fill_qty

    if total_qty <= 0:
        return None

    vwap_exit = total_notional / total_qty
    if trade["action"] == "BUY":
        return round((vwap_exit - entry_price) / entry_price * 100, 4)
    return round((entry_price - vwap_exit) / entry_price * 100, 4)
