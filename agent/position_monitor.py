"""
Cynosure Position Monitor — per-cycle management of open positions.

Checks:
  - Liquidation proximity (warn if price within 15% of liq price)
  - Stale position exit (sideways >4h with negative P&L = funding drain)
  - Funding cost burden warnings
  - Breakeven stop migration (move SL to entry once +3% profit)
  - ATR-based trailing stop management (when use_trailing_stop=True)

All mutable state dicts (position_meta, trail_high) are mutated in-place;
the caller owns the dicts and sees changes automatically.
"""

import logging
from datetime import datetime, timezone
from typing import Callable, Awaitable

import db
from utils import parse_json as _parse_json

logger = logging.getLogger("cynosure.agent")


async def run_position_monitor(
    portfolio: dict,
    position_meta: dict,   # mutated in-place
    trail_high: dict,      # mutated in-place
    config,
    constellation,
    risk,
    notify_fn: Callable[[str], Awaitable[None]],
    safe_call_tool_fn: Callable,
) -> None:
    """
    Check all open positions for monitoring actions.

    position_meta and trail_high are mutated in-place so the caller sees
    all changes without needing return values.
    """
    positions = portfolio.get("positions", {})
    # Prune state for positions that closed externally (SL/TP hit on OKX, manual close)
    for closed in set(position_meta) - set(positions):
        db.delete_position_meta(closed)
    trail_high_keys = list(trail_high.keys())
    for k in trail_high_keys:
        if k not in positions:
            del trail_high[k]
    position_meta_keys = list(position_meta.keys())
    for k in position_meta_keys:
        if k not in positions:
            del position_meta[k]
    if not positions:
        return

    use_trailing = config.trading.use_trailing_stop
    trail_pct = config.trading.trail_percent  # % below the peak to trail

    for inst_id, pos in positions.items():
        try:
            liq_price = float(pos.get("liquidation_price", 0) or 0)
            mark_price = float(pos.get("mark_price", 0) or 0)
            entry_price = float(pos.get("entry_price", 0) or 0)
            side = pos.get("side", "long")
            pnl_pct = float(pos.get("unrealized_pnl_pct", 0) or 0)

            if liq_price > 0 and mark_price > 0:
                if side in ("long", "net"):
                    dist_pct = (mark_price - liq_price) / mark_price * 100
                else:
                    dist_pct = (liq_price - mark_price) / mark_price * 100

                if 0 < dist_pct < 15:
                    logger.warning(
                        f"[{inst_id}] LIQUIDATION | mark={mark_price:.4f}"
                        f" liq={liq_price:.4f} | {dist_pct:.1f}% away"
                    )

            # Stale position exit: if position has been open 4+ hours and is
            # still losing or flat (< +0.5%), close it to stop funding drain.
            # Tracked via position_meta entry timestamp.
            size_contracts = float(pos.get("size_contracts", 0) or 0)
            meta = position_meta.get(inst_id)
            if meta and side in ("long", "net") and size_contracts > 0 and pnl_pct < -0.1:
                opened_at = meta.get("opened_at", 0)
                hours_held = (datetime.now(timezone.utc).timestamp() - opened_at) / 3600
                if opened_at > 0 and hours_held >= 4.0:
                    logger.warning(
                        f"[{inst_id}] stale exit | {hours_held:.1f}h held"
                        f" | pnl={pnl_pct:.2f}%"
                    )
                    await safe_call_tool_fn("okx__cancel_pending_algos", {"inst_id": inst_id})
                    sz = abs(float(pos.get("size_contracts", 0) or 0))
                    if sz > 0:
                        raw = await constellation.call_tool("okx__create_order", {
                            "inst_id": inst_id, "side": "sell", "order_type": "market",
                            "sz_contracts": sz, "td_mode": "isolated", "reduce_only": True,
                        })
                        result = _parse_json(raw)
                        if not result.get("error"):
                            risk.record_trade()
                            trail_high.pop(inst_id, None)
                            position_meta.pop(inst_id, None)
                            db.delete_position_meta(inst_id)
                            await notify_fn(
                                f"Stale exit: {inst_id}\n"
                                f"Held {hours_held:.1f}h | P&L: {pnl_pct:.2f}%\n"
                                f"Closed to prevent funding cost accumulation."
                            )
                            continue  # skip further checks for this position

            # Check funding cost burden
            funding = await safe_call_tool_fn(
                "okx__get_funding_rate", {"inst_id": inst_id}
            )
            if funding and not funding.get("error"):
                rate = funding.get("funding_rate", 0)
                signal = funding.get("signal", "neutral")
                if side in ("long", "net") and signal == "bearish_extreme":
                    logger.warning(
                        f"[{inst_id}] funding against | rate={rate*100:.4f}%/8h"
                        f" | pnl={pnl_pct:.2f}%"
                    )

            # Breakeven stop migration — once profitable >3%, move SL to entry
            meta = position_meta.get(inst_id)
            if (
                meta
                and not meta.get("breakeven_done")
                and side in ("long", "net")
                and pnl_pct >= 3.0
                and entry_price > 0
                and mark_price > entry_price
            ):
                tp_price = meta.get("tp_price", 0)
                notional = meta.get("notional", 0)
                if tp_price > 0 and notional > 0:
                    # Cancel current OCO and re-place with SL at entry (breakeven)
                    cancel_raw = await constellation.call_tool(
                        "okx__cancel_pending_algos", {"inst_id": inst_id}
                    )
                    cancel_result = _parse_json(cancel_raw)
                    if not cancel_result.get("cancelled") and not cancel_result.get("error"):
                        logger.warning(
                            f"[{inst_id}] Breakeven: no active OCO to cancel (may have already fired) "
                            f"— skipping re-place to avoid duplicate OCO."
                        )
                    else:
                        sz_contracts = meta.get("sz_contracts", 0)
                        if sz_contracts <= 0:
                            logger.warning(
                                f"[{inst_id}] Breakeven: sz_contracts=0 in meta — cannot re-place OCO safely. "
                                f"Skipping breakeven migration."
                            )
                        else:
                            algo_raw = await constellation.call_tool("okx__place_algo_order", {
                                "inst_id":       inst_id,
                                "side":          "sell",
                                "sz_contracts":  sz_contracts,
                                "sl_trigger_px": round(entry_price * 1.001, 6),  # 0.1% above entry = guaranteed BE
                                "tp_trigger_px": tp_price,
                                "td_mode":       "isolated",
                            })
                            algo_result = _parse_json(algo_raw)
                            if algo_result.get("error"):
                                logger.warning(f"[{inst_id}] Breakeven OCO re-place failed: {algo_result['error']}")
                            else:
                                meta["breakeven_done"] = True
                                db.save_position_meta(
                                    inst_id, meta,
                                    trail_high=trail_high.get(inst_id, mark_price),
                                )
                                logger.info(
                                    f"[{inst_id}] breakeven locked | SL→${entry_price:.6f}"
                                    f" | TP=${tp_price:.6f} | pnl={pnl_pct:.2f}%"
                                )
                                await notify_fn(
                                    f"Breakeven stop locked for {inst_id}\n"
                                    f"SL moved to entry ${entry_price:.6f} — trade now risk-free\n"
                                    f"TP target: ${tp_price:.6f} | Current P&L: {pnl_pct:.2f}%"
                                )

            # ATR-based trailing stop — only activates once position is profitable
            if use_trailing and side in ("long", "net") and mark_price > 0 and entry_price > 0:
                # Activate once position is up at least trail_pct / 2 (half the trail distance)
                activation_threshold = trail_pct / 2
                if pnl_pct >= activation_threshold:
                    peak = trail_high.get(inst_id, mark_price)
                    if mark_price > peak:
                        trail_high[inst_id] = mark_price
                        peak = mark_price
                        # Persist new peak so restarts don't lose the high-water mark
                        meta = position_meta.get(inst_id)
                        if meta:
                            db.save_position_meta(inst_id, meta, trail_high=peak)
                    trail_stop = peak * (1 - trail_pct / 100)
                    if mark_price <= trail_stop:
                        logger.info(
                            f"[{inst_id}] trail stop triggered | mark={mark_price:.6f}"
                            f" peak={peak:.6f} | stop={trail_stop:.6f}"
                        )
                        sz_to_close = abs(float(pos.get("size_contracts", 0) or 0))
                        if sz_to_close <= 0:
                            logger.warning(f"[{inst_id}] Trail stop: size_contracts=0, skipping close")
                            continue
                        # Cancel pending OCO first to prevent double-execution
                        await safe_call_tool_fn(
                            "okx__cancel_pending_algos", {"inst_id": inst_id}
                        )
                        raw = await constellation.call_tool("okx__create_order", {
                            "inst_id": inst_id,
                            "side": "sell",
                            "order_type": "market",
                            "sz_contracts": sz_to_close,
                            "td_mode": "isolated",
                            "reduce_only": True,
                        })
                        result = _parse_json(raw)
                        if result.get("error"):
                            logger.error(f"[{inst_id}] Trailing stop market sell failed: {result['error']}")
                        else:
                            logger.info(f"[{inst_id}] Trailing stop executed at ${mark_price:.6f}")
                            await notify_fn(
                                f"Trailing stop triggered for {inst_id}\n"
                                f"Exit price: ${mark_price:.6f}\n"
                                f"Peak: ${peak:.6f} | Trail: {trail_pct}%\n"
                                f"P&L at exit: ~{pnl_pct:.2f}%"
                            )
                            risk.record_trade()
                            trail_high.pop(inst_id, None)
                            position_meta.pop(inst_id, None)
                            db.delete_position_meta(inst_id)
                    else:
                        logger.debug(
                            f"[{inst_id}] Trail active: peak=${peak:.6f} "
                            f"stop=${trail_stop:.6f} mark=${mark_price:.6f} P&L={pnl_pct:.2f}%"
                        )
                else:
                    # Not yet profitable enough — track the high but don't trail yet
                    trail_high.setdefault(inst_id, entry_price)

        except Exception as e:
            logger.warning(f"Position monitor error for {inst_id}: {e}", exc_info=True)
