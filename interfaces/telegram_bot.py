"""
Cynosure Telegram Bot — rich interactive interface.

Features:
  - HTML-formatted messages with emoji and bold/code styling
  - Inline keyboard buttons on every response (one-tap navigation)
  - Callback query handling (button presses, no retyping)
  - Halt/resume via Yes/No buttons — no text confirmation needed
  - Loading state: sends ⏳ immediately, edits with real data
  - Signal history display from DB
  - AI lesson viewer
  - Next-cycle countdown

Commands:
  /start /help   — dashboard with quick-action buttons
  /status        — portfolio, positions, P&L, mode
  /trades        — today's trades with full reasoning
  /signals       — latest computed signal trend per ticker
  /stats         — 30-day performance metrics
  /week          — weekly summary (win rate, best/worst)
  /regime        — current market regime + effects
  /watchlist     — instruments being scanned
  /health        — heartbeat age, DB, system status
  /lessons       — AI-generated trading lessons from review
  /positions     — open positions detail (unrealized P&L)
  /halt          — halt trading (inline Yes/No buttons)
  /resume        — resume trading
  /close TICKER  — market-close a specific position
  /closeall      — market-close all open positions
  /state         — agent current task and cycle progress
"""

import asyncio
import logging
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from datetime import datetime, timedelta
from typing import Optional

from halt import is_halted as _is_halted, set_halt as _set_halt

logger = logging.getLogger("cynosure.telegram")

HEARTBEAT_FILE = "memory/heartbeat.json"


# ------------------------------------------------------------------
# Live OKX query — bypasses DB to show real-time account data
# ------------------------------------------------------------------

def _fetch_live_okx() -> dict:
    """
    Query OKX directly for account balance and positions.
    Returns {"value": float, "cash": float, "positions": [...], "flag": str}
    or empty dict on failure.
    """
    try:
        import yaml
        import okx.Account as Account

        with open("config.yaml") as f:
            cfg = yaml.safe_load(f)

        okx_cfg = cfg.get("apis", {}).get("okx", {})
        api_key = okx_cfg.get("api_key", "")
        secret_key = okx_cfg.get("secret_key", "")
        passphrase = okx_cfg.get("passphrase", "")
        flag = str(okx_cfg.get("flag", "1"))

        account_api = Account.AccountAPI(api_key, secret_key, passphrase, False, flag)

        # Fetch account balance
        r = account_api.get_account_balance()
        if not isinstance(r, dict) or r.get("code") != "0":
            logger.warning(f"OKX account query failed: {r}")
            return {}

        d = r["data"][0]
        details = d.get("details", [])
        usdt = next((x for x in details if x.get("ccy") == "USDT"), {})
        total_eq = float(d.get("totalEq", 0))
        adj_eq = float(d.get("adjEq", 0) or total_eq)
        avail_eq = float(usdt.get("availEq", 0) or usdt.get("availBal", 0))

        # Fetch positions
        pr = account_api.get_positions()
        positions = []
        if isinstance(pr, dict) and pr.get("code") == "0":
            for p in pr["data"]:
                positions.append({
                    "ticker": p.get("instId", ""),
                    "qty": float(p.get("pos", 0)),
                    "market_value": float(p.get("notionalUsd", 0) or 0),
                    "avg_entry_price": float(p.get("avgPx", 0) or 0),
                    "unrealized_plpc": float(p.get("uplRatio", 0) or 0),
                    "mark_price": float(p.get("markPx", 0) or 0),
                    "unrealized_pnl": float(p.get("upl", 0) or 0),
                    "leverage": float(p.get("lever", 1) or 1),
                    "liq_price": float(p.get("liqPx", 0) or 0),
                })

        return {
            "value": adj_eq or total_eq,
            "cash": avail_eq,
            "positions": positions,
            "flag": flag,
        }
    except Exception as e:
        logger.warning(f"Live OKX fetch failed: {e}")
        return {}


def _close_position(inst_id: str) -> dict:
    """Market-close a single position directly via OKX API."""
    try:
        import yaml
        import okx.Trade as Trade
        import okx.Account as Account

        with open("config.yaml") as f:
            cfg = yaml.safe_load(f)
        okx_cfg = cfg.get("apis", {}).get("okx", {})
        api_key    = okx_cfg.get("api_key", "")
        secret_key = okx_cfg.get("secret_key", "")
        passphrase = okx_cfg.get("passphrase", "")
        flag       = str(okx_cfg.get("flag", "1"))

        trade_api   = Trade.TradeAPI(api_key, secret_key, passphrase, False, flag)
        account_api = Account.AccountAPI(api_key, secret_key, passphrase, False, flag)

        # Find the position
        pr = account_api.get_positions()
        if not isinstance(pr, dict) or pr.get("code") != "0":
            return {"error": "Could not fetch positions from OKX"}

        pos = next((p for p in pr["data"] if p.get("instId") == inst_id), None)
        if not pos:
            return {"error": f"No open position found for {inst_id}"}

        sz   = float(pos.get("pos", 0))
        side = "sell" if sz > 0 else "buy"
        if sz == 0:
            return {"error": f"Position size is 0 for {inst_id}"}

        td_mode = pos.get("mgnMode", "isolated")

        # Cancel algo orders first to prevent re-open or conflicting fills
        try:
            algos_r = trade_api.get_algo_order_list(ordType="oco,conditional", instId=inst_id)
            if isinstance(algos_r, dict) and algos_r.get("code") == "0":
                algo_ids = [a["algoId"] for a in algos_r.get("data", []) if a.get("algoId")]
                if algo_ids:
                    trade_api.cancel_algo_order([{"instId": inst_id, "algoId": aid} for aid in algo_ids])
        except Exception:
            pass

        r = trade_api.place_order(
            instId=inst_id,
            tdMode=td_mode,
            side=side,
            ordType="market",
            sz=str(abs(sz)),
            reduceOnly="true",
        )
        if not isinstance(r, dict) or r.get("code") != "0":
            d0 = (r.get("data") or [{}])[0]
            return {"error": f"OKX error: {d0.get('sMsg') or r.get('msg', 'unknown')}"}

        d0 = (r.get("data") or [{}])[0]
        mark = float(pos.get("markPx", 0) or 0)
        upl  = float(pos.get("uplRatio", 0) or 0)
        return {
            "ok": True,
            "order_id": d0.get("ordId"),
            "inst_id": inst_id,
            "sz": abs(sz),
            "mark_price": mark,
            "pnl_pct": upl * 100,
        }
    except Exception as e:
        return {"error": str(e)}


def _close_all_positions() -> dict:
    """Market-close ALL open positions."""
    live = _fetch_live_okx()
    positions = live.get("positions", [])
    if not positions:
        return {"closed": [], "errors": [], "message": "No open positions to close."}

    closed, errors = [], []
    for pos in positions:
        inst_id = pos.get("ticker", "")
        if not inst_id:
            continue
        result = _close_position(inst_id)
        if result.get("ok"):
            closed.append(inst_id)
        else:
            errors.append(f"{inst_id}: {result.get('error', '?')}")
    return {"closed": closed, "errors": errors}


# ------------------------------------------------------------------
# Telegram API helpers
# ------------------------------------------------------------------

async def _tg_get(token: str, method: str, params: dict = None, timeout: int = 10) -> dict:
    import aiohttp
    url = f"https://api.telegram.org/bot{token}/{method}"
    async with aiohttp.ClientSession() as s:
        r = await s.get(url, params=params or {}, timeout=aiohttp.ClientTimeout(total=timeout))
        return await r.json(content_type=None)


async def _tg_post(token: str, method: str, payload: dict) -> dict:
    import aiohttp
    url = f"https://api.telegram.org/bot{token}/{method}"
    async with aiohttp.ClientSession() as s:
        r = await s.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=15))
        return await r.json(content_type=None)


async def send_message(token: str, chat_id: str, text: str) -> dict:
    """Send plain HTML message. Used by watchdog alerts."""
    return await _tg_post(token, "sendMessage", {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
    })


async def _send(token: str, chat_id: str, html: str, buttons: list[list[dict]] = None) -> dict:
    """Send HTML message with optional inline keyboard."""
    payload: dict = {"chat_id": chat_id, "text": html, "parse_mode": "HTML"}
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}
    return await _tg_post(token, "sendMessage", payload)


async def _send_loading(token: str, chat_id: str) -> Optional[int]:
    """Send a ⏳ placeholder and return message_id for editing."""
    result = await _tg_post(token, "sendMessage", {
        "chat_id": chat_id, "text": "⏳ Loading...",
    })
    return result.get("result", {}).get("message_id")


async def _edit(token: str, chat_id: str, message_id: int, html: str, buttons: list[list[dict]] = None):
    """Edit an existing message in-place (replaces the ⏳ loading message)."""
    payload: dict = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": html,
        "parse_mode": "HTML",
    }
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}
    await _tg_post(token, "editMessageText", payload)


async def _answer_callback(token: str, callback_id: str, text: str = ""):
    """Acknowledge a callback query (removes the loading spinner on the button)."""
    await _tg_post(token, "answerCallbackQuery", {"callback_query_id": callback_id, "text": text})


# ------------------------------------------------------------------
# Inline keyboard layouts
# ------------------------------------------------------------------

NAV_BUTTONS = [
    [
        {"text": "📊 Status",   "callback_data": "status"},
        {"text": "📋 Trades",   "callback_data": "trades"},
        {"text": "📈 Stats",    "callback_data": "stats"},
    ],
    [
        {"text": "🔬 Signals",  "callback_data": "signals"},
        {"text": "🎓 Lessons",  "callback_data": "lessons"},
        {"text": "🌡 Regime",   "callback_data": "regime"},
    ],
    [
        {"text": "😰 Fear&Greed", "callback_data": "fear"},
        {"text": "📅 Week",     "callback_data": "week"},
        {"text": "👁 Watchlist","callback_data": "watchlist"},
    ],
    [
        {"text": "❤️ Health",   "callback_data": "health"},
        {"text": "🤖 State",    "callback_data": "state"},
        {"text": "📌 Positions","callback_data": "positions"},
    ],
]

HALT_BUTTONS = [
    [
        {"text": "✅ Yes, HALT trading", "callback_data": "halt_confirmed"},
        {"text": "❌ Cancel", "callback_data": "halt_cancel"},
    ]
]

STATUS_BUTTONS = [
    [
        {"text": "🔄 Refresh",    "callback_data": "status"},
        {"text": "📋 Trades",     "callback_data": "trades"},
        {"text": "📌 Positions",  "callback_data": "positions"},
    ],
    [
        {"text": "🤖 State",      "callback_data": "state"},
        {"text": "🛑 Halt",       "callback_data": "halt"},
        {"text": "❌ Close All",  "callback_data": "closeall_ask"},
    ],
]

TRADES_BUTTONS = [
    [
        {"text": "🔄 Refresh", "callback_data": "trades"},
        {"text": "📊 Status", "callback_data": "status"},
        {"text": "🎓 Lessons", "callback_data": "lessons"},
    ]
]

BACK_BUTTON = [[{"text": "⬅️ Back to Menu", "callback_data": "menu"}]]


# ------------------------------------------------------------------
# Response formatters — return HTML strings
# ------------------------------------------------------------------

def _pnl_icon(pnl: float) -> str:
    if pnl > 0: return "📈"
    if pnl < 0: return "📉"
    return "➡️"


def _action_icon(action: str) -> str:
    return {"BUY": "🟢", "SELL": "🔴", "SELL_ALL": "🔴", "HOLD": "⬜"}.get(action.upper(), "⚪")


def _regime_icon(regime: str) -> str:
    r = regime.lower()
    if "bull" in r: return "🟢"
    if "bear" in r: return "🔴"
    if "fear" in r: return "⛔"
    return "🟡"


def _ago(dt: datetime) -> str:
    diff = datetime.now() - dt
    mins = int(diff.total_seconds() // 60)
    if mins < 1: return "just now"
    if mins < 60: return f"{mins}m ago"
    return f"{mins // 60}h {mins % 60}m ago"


def _fmt_status() -> str:
    import db

    # Try live OKX data first; fall back to DB if unavailable
    live = _fetch_live_okx()

    if live:
        value = float(live.get("value") or 0)
        cash = float(live.get("cash") or 0)
        positions = live.get("positions", [])
        flag = live.get("flag", "1")
        mode = "🔴 LIVE" if flag == "0" else "🟡 DEMO"
        updated = datetime.now().strftime("%Y-%m-%d %H:%M:%S") + " (live)"
    else:
        latest = db.get_latest_performance()
        positions = db.get_positions()
        value = float(latest.get("portfolio_value") or 0)
        cash = float(latest.get("cash") or 0)
        updated = latest.get("date", "no data") + " (cached)"
        try:
            import yaml
            with open("config.yaml") as f:
                cfg = yaml.safe_load(f)
            flag = str(cfg.get("apis", {}).get("okx", {}).get("flag", "1"))
            mode = "🔴 LIVE" if flag == "0" else "🟡 DEMO"
        except Exception:
            mode = "unknown"

    stats = db.get_performance_stats(days=1)
    pnl = float(stats.get("avg_daily_pnl") or 0)

    # Regime from DB (not available via OKX directly)
    latest_perf = db.get_latest_performance()
    regime = latest_perf.get("regime", "unknown")
    halted = _is_halted()

    lines = [
        f"<b>📊 Portfolio Status</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"💰 <b>Value:</b>     <code>${value:,.2f}</code>",
        f"💵 <b>Cash:</b>      <code>${cash:,.2f}</code>",
        f"{_pnl_icon(pnl)} <b>P&amp;L today:</b> <code>{pnl:+.2f}%</code>",
        f"📋 <b>Positions:</b>  {len(positions)} open",
        "",
        f"<b>Mode:</b> {mode}  |  <b>Regime:</b> {_regime_icon(regime)} {regime.upper()}",
        f"{'⛔ <b>TRADING HALTED</b>' if halted else '✅ Trading active'}",
    ]

    if positions:
        lines.append("")
        lines.append("<b>Open Positions:</b>")
        for pos in positions:
            sym = pos.get("ticker", "?").replace("-USDT-SWAP", "")
            mv = float(pos.get("market_value") or 0)
            plpc = pos.get("unrealized_plpc")
            plpc_str = f"  ({float(plpc)*100:+.1f}%)" if plpc else ""
            entry = pos.get("avg_entry_price")
            entry_str = f"  entry ${float(entry):.5f}" if entry else ""
            lines.append(f"  <code>{sym}</code>: ${mv:.2f}{plpc_str}{entry_str}")

    lines.append(f"\n<i>Updated: {updated}</i>")
    return "\n".join(lines)


def _fmt_trades(n: int = 8) -> str:
    import db
    trades = db.get_today_trades()[:n]
    from datetime import date
    today = str(date.today())

    if not trades:
        return f"<b>📋 Trades Today</b>\n━━━━━━━━━━━━━━━━━━━━\nNo trades executed today ({today})."

    lines = [f"<b>📋 Trades Today</b> ({len(trades)})", "━━━━━━━━━━━━━━━━━━━━"]
    for i, t in enumerate(trades, 1):
        action = t.get("action", "?")
        sym = (t.get("ticker") or "?").replace("-USDT-SWAP", "")
        notional = t.get("notional")
        price = t.get("price_at_decision")
        conf = float(t.get("confidence") or 0)
        sigs = t.get("signals_aligned", "?")
        outcome = t.get("outcome", "open")
        pnl_pct = t.get("pnl_pct")
        reasoning = (t.get("reasoning") or "")[:180]

        notional_str = f"${notional:.2f}" if notional else "—"
        price_str = f"@ ${float(price):.5f}" if price else ""
        pnl_str = f" | P&L: <code>{float(pnl_pct):+.1f}%</code>" if pnl_pct is not None else ""
        outcome_icon = {"win": "✅", "loss": "❌", "open": "⏳"}.get(outcome, "⏳")

        lines.append(
            f"\n{_action_icon(action)} <b>{i}. {action} {sym}</b>"
            f"\n   {notional_str} {price_str} | {conf:.0%} conf | {sigs} signals {outcome_icon}{pnl_str}"
        )
        if reasoning:
            lines.append(f"   <i>{reasoning}{'…' if len(t.get('reasoning','')) > 180 else ''}</i>")

    return "\n".join(lines)


def _fmt_signals() -> str:
    import db
    try:
        import yaml
        with open("config.yaml") as f:
            cfg = yaml.safe_load(f)
        watchlist = cfg.get("watchlist", [])
    except Exception:
        watchlist = []

    if not watchlist:
        return "<b>🔬 Signal History</b>\n━━━━━━━━━━━━━━━━━━━━\nNo watchlist configured."

    lines = ["<b>🔬 Signal History</b> (last 3 cycles)", "━━━━━━━━━━━━━━━━━━━━"]
    any_data = False
    for ticker in watchlist[:6]:
        summary = db.get_signal_trend_summary(ticker)
        if summary:
            any_data = True
            sym = ticker.replace("-USDT-SWAP", "")
            lines.append(f"\n<b>{sym}:</b>")
            lines.append(f"<code>{summary}</code>")

    if not any_data:
        lines.append("\nNo signal history yet — will populate after first full cycle.")
    return "\n".join(lines)


def _fmt_regime() -> str:
    import db
    latest = db.get_latest_performance()
    regime = latest.get("regime", "unknown")
    date_str = latest.get("date", "no data yet")
    icon = _regime_icon(regime)

    effects = {
        "bull": "Full size | 70% confidence threshold | All entries allowed",
        "neutral": "75% size | 75% confidence threshold | All entries allowed",
        "bear": "40% size | 85% threshold | No new longs",
        "extreme_fear": "ALL ENTRIES BLOCKED | Only exits allowed",
    }
    effect = effects.get(regime.lower(), "Unknown regime")

    return (
        f"<b>🌡 Market Regime</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"{icon} <b>{regime.upper()}</b>\n"
        f"<i>As of: {date_str}</i>\n\n"
        f"<b>Effect:</b> {effect}\n\n"
        "<b>All regimes:</b>\n"
        "🟢 BULL        — full size, 70% threshold\n"
        "🟡 NEUTRAL     — 75% size, 75% threshold\n"
        "🔴 BEAR        — 40% size, 85%, no longs\n"
        "⛔ EXTREME_FEAR — all entries blocked"
    )


def _fmt_stats(days: int = 30) -> str:
    import db
    stats = db.get_performance_stats(days=days)
    wr = float(stats.get("win_rate") or 0)
    sharpe = float(stats.get("sharpe_ratio") or 0)
    dd = float(stats.get("max_drawdown") or 0)
    avg_pnl = float(stats.get("avg_daily_pnl") or 0)
    total = stats.get("total_trades", 0)
    closed = stats.get("closed_trades", 0)
    tdays = stats.get("trading_days", 0)
    avg_win = float(stats.get("avg_win_pct") or 0)
    avg_loss = float(stats.get("avg_loss_pct") or 0)

    wr_icon = "✅" if wr >= 0.52 else "⚠️"
    sharpe_icon = "✅" if sharpe >= 0.8 else "⚠️"
    dd_icon = "✅" if dd < 20 else "🔴"

    return (
        f"<b>📈 Performance ({days}d)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"{wr_icon} <b>Win rate:</b>    <code>{wr:.1%}</code>  (target ≥52%)\n"
        f"{sharpe_icon} <b>Sharpe:</b>      <code>{sharpe:.2f}</code>  (target ≥0.8)\n"
        f"{dd_icon} <b>Max drawdown:</b> <code>{dd:.1f}%</code>\n"
        f"{_pnl_icon(avg_pnl)} <b>Avg daily P&amp;L:</b> <code>{avg_pnl:+.2f}%</code>\n"
        f"📊 <b>Trades:</b>      {total} total / {closed} closed\n"
        f"📅 <b>Trading days:</b> {tdays}\n"
        f"💹 <b>Avg win:</b>     <code>+{avg_win:.1f}%</code>  |  "
        f"<b>Avg loss:</b> <code>-{avg_loss:.1f}%</code>"
    )


def _fmt_week() -> str:
    import db
    s = db.get_weekly_summary()
    wr = float(s.get("win_rate") or 0)
    pnl = float(s.get("weekly_pnl_pct") or 0)
    best = s.get("best_trade")
    worst = s.get("worst_trade")

    lines = [
        "<b>📅 Weekly Summary</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"{_pnl_icon(pnl)} <b>Weekly P&amp;L:</b>  <code>{pnl:+.2f}%</code>",
        f"🏆 <b>Win rate:</b>    <code>{wr:.1%}</code> ({s.get('win_count',0)}/{s.get('trade_count',0)} trades)",
        f"📅 <b>Trading days:</b> {s.get('trading_days', 0)}",
    ]
    if best and best.get("pnl_pct") is not None:
        sym = (best.get("ticker") or "?").replace("-USDT-SWAP", "")
        lines.append(f"✅ <b>Best:</b>  {sym} {best.get('action')} <code>{float(best['pnl_pct']):+.1f}%</code>")
    if worst and worst.get("pnl_pct") is not None:
        sym = (worst.get("ticker") or "?").replace("-USDT-SWAP", "")
        lines.append(f"❌ <b>Worst:</b> {sym} {worst.get('action')} <code>{float(worst['pnl_pct']):+.1f}%</code>")
    return "\n".join(lines)


def _fmt_watchlist() -> str:
    try:
        import yaml
        with open("config.yaml") as f:
            cfg = yaml.safe_load(f)
        watchlist = cfg.get("watchlist", [])
        flag = str(cfg.get("apis", {}).get("okx", {}).get("flag", "1"))
        mode = "🔴 LIVE" if flag == "0" else "🟡 DEMO"
        interval = cfg.get("schedule", {}).get("analysis_interval_mins", "?")
        lines = [
            f"<b>👁 Watchlist</b> ({len(watchlist)} tickers)",
            "━━━━━━━━━━━━━━━━━━━━",
            f"<b>Mode:</b> {mode}  |  <b>Cycle:</b> every {interval} min",
            "",
        ]
        for t in watchlist:
            sym = t.replace("-USDT-SWAP", "")
            lines.append(f"  • <code>{sym}</code>")
        return "\n".join(lines)
    except Exception:
        return "<b>👁 Watchlist</b>\nCould not read config.yaml."


def _fmt_health() -> str:
    import db
    import json as _json
    from pathlib import Path

    positions = db.get_positions()
    trades_today = db.get_today_trades()
    halted = _is_halted()
    db_ok = os.path.exists(db.DB_PATH)

    # Heartbeat age
    hb_str = "no heartbeat yet"
    try:
        data = _json.loads(Path(HEARTBEAT_FILE).read_text())
        last_beat = datetime.fromisoformat(data["timestamp"])
        age_min = int((datetime.now() - last_beat).total_seconds() // 60)
        hb_str = f"{_ago(last_beat)} ({age_min}m old)"
        hb_icon = "✅" if age_min < 20 else "⚠️" if age_min < 60 else "🔴"
    except Exception:
        hb_icon = "⚠️"

    last_sync = positions[0].get("updated_at", "never") if positions else "never"

    lines = [
        "<b>❤️ System Health</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"{hb_icon} <b>Last heartbeat:</b> {hb_str}",
        f"{'⛔' if halted else '✅'} <b>Trading:</b>      {'HALTED' if halted else 'Active'}",
        f"{'✅' if db_ok else '🔴'} <b>Database:</b>     {'OK' if db_ok else 'MISSING'}",
        f"📋 <b>Trades today:</b>  {len(trades_today)}",
        f"💾 <b>Positions sync:</b> {last_sync}",
        f"📁 <b>Memory dir:</b>    {'OK' if os.path.isdir('memory') else 'Missing'}",
    ]
    return "\n".join(lines)


def _fmt_lessons() -> str:
    import db
    lessons = db.get_lessons(n=10)
    if not lessons:
        return (
            "<b>🎓 AI Lessons</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "No lessons generated yet.\nLessons are created during the daily review."
        )
    lines = ["<b>🎓 AI-Generated Trading Lessons</b>", "━━━━━━━━━━━━━━━━━━━━"]
    for i, lesson in enumerate(lessons, 1):
        lines.append(f"{i}. {lesson}")
    return "\n".join(lines)


def _fmt_positions() -> str:
    import db

    # Try live OKX data first; fall back to DB
    live = _fetch_live_okx()
    if live and live.get("positions") is not None:
        positions = live.get("positions", [])
        source = "live"
    else:
        positions = db.get_positions()
        source = "cached"

    if not positions:
        return "<b>📌 Open Positions</b>\n━━━━━━━━━━━━━━━━━━━━\nNo open positions."

    lines = [f"<b>📌 Open Positions</b> ({len(positions)}) [{source}]", "━━━━━━━━━━━━━━━━━━━━"]
    for pos in positions:
        sym = (pos.get("ticker") or "?").replace("-USDT-SWAP", "")
        qty = pos.get("qty", "?")
        mv = float(pos.get("market_value") or 0)
        entry = pos.get("avg_entry_price")
        plpc = pos.get("unrealized_plpc")
        updated = pos.get("updated_at", "")

        plpc_val = float(plpc) * 100 if plpc else None
        plpc_str = f"{plpc_val:+.2f}%" if plpc_val is not None else "n/a"
        plpc_icon = _pnl_icon(plpc_val or 0)
        entry_str = f"${float(entry):.6f}" if entry else "unknown"
        updated_str = ""
        if updated:
            try:
                updated_str = _ago(datetime.fromisoformat(updated))
            except Exception:
                updated_str = updated[:16]

        # Live data may include extra fields
        mark_price = pos.get("mark_price")
        mark_str = f"\n  Mark price:   <code>${float(mark_price):.6f}</code>" if mark_price else ""
        upnl = pos.get("unrealized_pnl")
        upnl_str = f"\n  Unrealized $: <code>${float(upnl):+.4f}</code>" if upnl else ""

        lines.append(
            f"\n<b>{sym}</b>\n"
            f"  Qty:           <code>{qty}</code>\n"
            f"  Market value:  <code>${mv:.2f}</code>\n"
            f"  Avg entry:     <code>{entry_str}</code>\n"
            f"  Unrealized:    <code>{plpc_str}</code> {plpc_icon}"
            f"{mark_str}{upnl_str}"
        )
        if updated_str:
            lines.append(f"  <i>Synced: {updated_str}</i>")
    return "\n".join(lines)


def _fmt_fear_greed() -> str:
    """Fetch and format the current Fear & Greed index."""
    try:
        import urllib.request, json as _json
        url = "https://api.alternative.me/fng/?limit=2&format=json"
        req = urllib.request.Request(url, headers={"User-Agent": "Cynosure/1.0"})
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = _json.loads(resp.read().decode())
        items = data.get("data", [])
        if not items:
            return "<b>F&amp;G</b>\nData unavailable."

        today = items[0]
        val = int(today.get("value", 50))
        label = today.get("value_classification", "Neutral")

        if val <= 20:
            emoji, interp = "😱", "Extreme Fear — market panicking. Contrarian BUY signal."
        elif val <= 40:
            emoji, interp = "😰", "Fear — cautious. High-confidence setups only."
        elif val <= 60:
            emoji, interp = "😐", "Neutral — balanced sentiment."
        elif val <= 80:
            emoji, interp = "😄", "Greed — elevated optimism. Be selective."
        else:
            emoji, interp = "🤑", "Extreme Greed — euphoria. Consider tightening exits."

        trend = ""
        if len(items) > 1:
            yest = int(items[1].get("value", 50))
            diff = val - yest
            trend = f"\n📊 <b>Yesterday:</b> {yest}/100 ({diff:+d})"

        return (
            f"<b>{emoji} Fear &amp; Greed Index</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"<b>Score:</b> <code>{val}/100</code>\n"
            f"<b>Label:</b> {label}{trend}\n\n"
            f"<i>{interp}</i>"
        )
    except Exception as e:
        return f"<b>F&amp;G</b>\nFetch failed: {e}"


def _fmt_state() -> str:
    """Format the agent's current state from memory/agent_state.json."""
    import json as _json
    from pathlib import Path

    state_file = Path("memory/agent_state.json")
    if not state_file.exists():
        return (
            "<b>🤖 Agent State</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "No state file yet — agent hasn't started a cycle."
        )
    try:
        state = _json.loads(state_file.read_text())
    except Exception as e:
        return f"<b>🤖 Agent State</b>\nCould not read state: {e}"

    status = state.get("status", "unknown").upper()
    updated = state.get("updated_at", "")
    ticker  = state.get("ticker", "")
    progress = state.get("progress", "")
    action  = state.get("action", "")
    confidence = state.get("confidence", "")
    last_cycle = state.get("last_cycle", "")
    trades_today = state.get("trades_today", "")
    cycle = state.get("cycle", "")

    status_icon = {
        "IDLE": "💤",
        "ANALYZING": "🔍",
        "EXECUTING": "⚡",
        "SLEEPING": "💤",
    }.get(status, "❓")

    lines = [
        "<b>🤖 Agent State</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"{status_icon} <b>Status:</b> <code>{status}</code>",
    ]
    if ticker:
        sym = ticker.replace("-USDT-SWAP", "")
        line = f"📍 <b>Ticker:</b>  <code>{sym}</code>"
        if progress:
            line += f"  ({progress})"
        lines.append(line)
    if action:
        conf_str = f"  conf={float(confidence):.0%}" if confidence else ""
        lines.append(f"⚡ <b>Action:</b>  <code>{action}</code>{conf_str}")
    if cycle:
        lines.append(f"🔄 <b>Cycle:</b>   #{cycle}")
    if trades_today:
        lines.append(f"📋 <b>Trades today:</b> {trades_today}")
    if last_cycle:
        try:
            from datetime import datetime, timezone
            dt = datetime.fromisoformat(last_cycle)
            mins = int((datetime.now(timezone.utc) - dt).total_seconds() // 60)
            lines.append(f"🕐 <b>Last cycle:</b> {mins}m ago")
        except Exception:
            lines.append(f"🕐 <b>Last cycle:</b> {last_cycle[:16]}")
    if updated:
        try:
            from datetime import datetime, timezone
            dt = datetime.fromisoformat(updated)
            secs = int((datetime.now(timezone.utc) - dt).total_seconds())
            lines.append(f"\n<i>Updated {secs}s ago</i>")
        except Exception:
            pass

    return "\n".join(lines)


def _fmt_close_confirm(inst_id: str) -> str:
    """Show position details before confirming a manual close."""
    live = _fetch_live_okx()
    positions = live.get("positions", [])
    pos = next((p for p in positions if p.get("ticker") == inst_id), None)

    sym = inst_id.replace("-USDT-SWAP", "")
    if not pos:
        return (
            f"<b>⚠️ Close {sym}?</b>\n\n"
            f"No open position found for <code>{inst_id}</code>.\n"
            "It may already be closed."
        )

    mv     = float(pos.get("market_value") or 0)
    entry  = float(pos.get("avg_entry_price") or 0)
    mark   = float(pos.get("mark_price") or 0)
    plpc   = float(pos.get("unrealized_plpc") or 0) * 100
    upnl   = float(pos.get("unrealized_pnl") or 0)
    plpc_icon = "📈" if plpc >= 0 else "📉"

    return (
        f"<b>⚠️ Close {sym}?</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"💰 <b>Notional:</b>  <code>${mv:.2f}</code>\n"
        f"📥 <b>Entry:</b>     <code>${entry:.4g}</code>\n"
        f"📍 <b>Mark:</b>      <code>${mark:.4g}</code>\n"
        f"{plpc_icon} <b>Unrealized:</b> <code>{plpc:+.2f}% (${upnl:+.4f})</code>\n\n"
        "<i>This will place a market SELL order immediately.</i>"
    )


def _fmt_help() -> str:
    return (
        "<b>🤖 Cynosure Bot</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Tap a button below or type a command:\n\n"
        "<b>Data commands:</b>\n"
        "/status    — portfolio + P&amp;L\n"
        "/trades    — today's trades\n"
        "/positions — open positions detail\n"
        "/signals   — signal trend history\n"
        "/stats     — 30-day performance\n"
        "/week      — weekly summary\n"
        "/regime    — market regime\n"
        "/fear      — Fear &amp; Greed index\n"
        "/watchlist — monitored tickers\n"
        "/health    — system heartbeat\n"
        "/lessons   — AI trading lessons\n\n"
        "<b>Control:</b>\n"
        "/halt      — stop all trading\n"
        "/resume    — re-enable trading\n"
        "/close TICKER — close a specific position\n"
        "/closeall   — close all positions\n"
        "/state      — agent current task\n"
        "/help      — this message"
    )


# ------------------------------------------------------------------
# Intent dispatch
# ------------------------------------------------------------------

INTENT_MAP = {
    "status":    ["status", "portfolio", "balance", "value", "account", "holding"],
    "trades":    ["trade", "order", "executed", "what did", "bought", "sold"],
    "positions": ["position", "open pos", "holding"],
    "signals":   ["signal", "rsi", "momentum", "timesfm", "indicator", "technical"],
    "stats":     ["stat", "performance", "pnl", "profit", "loss", "win rate", "sharpe", "making money", "return"],
    "week":      ["week", "weekly", "7 day", "seven day"],
    "regime":    ["regime", "market", "bull", "bear", "fear", "condition"],
    "watchlist": ["watch", "looking at", "monitoring", "scanning", "ticker"],
    "health":    ["health", "alive", "running", "heartbeat", "ok?"],
    "lessons":   ["lesson", "learn", "coach", "advice", "tip"],
    "fear":      ["fear", "greed", "sentiment", "fg", "f&g", "market mood"],
    "halt":      ["halt", "stop trading", "pause", "freeze", "emergency"],
    "resume":    ["resume", "start trading", "unpause", "re-enable", "go"],
    "state":     ["state", "what are you doing", "current task", "agent status", "busy"],
    "closeall":  ["close all", "closeall", "exit all", "sell all positions"],
    "help":      ["help", "commands", "what can", "options"],
}


def _parse_intent(text: str) -> Optional[str]:
    t = text.lower().strip().lstrip("/")
    for intent, keywords in INTENT_MAP.items():
        if any(k in t for k in keywords):
            return intent
    return None


# ------------------------------------------------------------------
# Message / callback routing
# ------------------------------------------------------------------

async def _dispatch_intent(
    token: str,
    chat_id: str,
    intent: str,
    message_id: Optional[int] = None,
    callback_id: Optional[str] = None,
):
    """
    Resolve intent → HTML + buttons, then either edit an existing message
    (when called from a callback) or send a new one.
    """
    if callback_id:
        await _answer_callback(token, callback_id)

    if intent == "menu":
        html, buttons = _fmt_help(), NAV_BUTTONS
    elif intent == "status":
        html, buttons = await asyncio.to_thread(_fmt_status), STATUS_BUTTONS
    elif intent == "trades":
        html, buttons = await asyncio.to_thread(_fmt_trades), TRADES_BUTTONS
    elif intent == "positions":
        live = await asyncio.to_thread(_fetch_live_okx)
        html = await asyncio.to_thread(_fmt_positions)
        # Add per-position close buttons
        close_btns = []
        for pos in live.get("positions", []):
            inst_id = pos.get("ticker", "")
            if inst_id:
                sym = inst_id.replace("-USDT-SWAP", "")
                close_btns.append({"text": f"❌ Close {sym}", "callback_data": f"close_ask:{inst_id}"})
        btn_rows = [close_btns[i:i+2] for i in range(0, len(close_btns), 2)]
        btn_rows.append(BACK_BUTTON[0])
        buttons = btn_rows if close_btns else BACK_BUTTON
    elif intent == "signals":
        html, buttons = await asyncio.to_thread(_fmt_signals), BACK_BUTTON
    elif intent == "stats":
        html, buttons = await asyncio.to_thread(_fmt_stats), BACK_BUTTON
    elif intent == "week":
        html, buttons = await asyncio.to_thread(_fmt_week), BACK_BUTTON
    elif intent == "regime":
        html, buttons = await asyncio.to_thread(_fmt_regime), BACK_BUTTON
    elif intent == "watchlist":
        html, buttons = await asyncio.to_thread(_fmt_watchlist), BACK_BUTTON
    elif intent == "health":
        html, buttons = await asyncio.to_thread(_fmt_health), BACK_BUTTON
    elif intent == "lessons":
        html, buttons = await asyncio.to_thread(_fmt_lessons), BACK_BUTTON
    elif intent == "fear":
        html, buttons = await asyncio.to_thread(_fmt_fear_greed), BACK_BUTTON
    elif intent == "halt":
        if _is_halted():
            html = "⛔ Trading is already <b>HALTED</b>.\nSend /resume or press below to re-enable."
            buttons = [[{"text": "▶️ Resume Trading", "callback_data": "resume"}]]
        else:
            html = (
                "⚠️ <b>Halt Trading?</b>\n\n"
                "This will stop all new orders immediately.\n"
                "Existing positions and stop-loss orders remain active."
            )
            buttons = HALT_BUTTONS
    elif intent == "halt_confirmed":
        _set_halt(True)
        html = "⛔ <b>TRADING HALTED</b>\nNo new orders will be placed.\nSend /resume to re-enable."
        buttons = [[{"text": "▶️ Resume Trading", "callback_data": "resume"}]]
    elif intent == "halt_cancel":
        html = "✅ Halt cancelled. Trading continues normally."
        buttons = STATUS_BUTTONS
    elif intent == "resume":
        if not _is_halted():
            html = "✅ Trading is already <b>active</b> — nothing to resume."
        else:
            _set_halt(False)
            html = "▶️ <b>Trading RESUMED</b>\nThe agent will execute orders on the next analysis cycle."
        buttons = STATUS_BUTTONS
    elif intent == "state":
        html, buttons = await asyncio.to_thread(_fmt_state), BACK_BUTTON
    elif intent == "closeall_ask":
        live = await asyncio.to_thread(_fetch_live_okx)
        positions = live.get("positions", [])
        if not positions:
            html = "✅ No open positions to close."
            buttons = BACK_BUTTON
        else:
            pos_list = "\n".join(
                f"  • <code>{p.get('ticker','?').replace('-USDT-SWAP','')}</code> ${float(p.get('market_value',0)):.2f}"
                for p in positions
            )
            html = (
                f"<b>⚠️ Close ALL Positions?</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"{pos_list}\n\n"
                "<i>This will place market SELL orders for all positions immediately.</i>"
            )
            buttons = [
                [
                    {"text": "✅ Yes, close ALL", "callback_data": "closeall_confirm"},
                    {"text": "❌ Cancel",          "callback_data": "status"},
                ]
            ]
    elif intent == "closeall_confirm":
        result = await asyncio.to_thread(_close_all_positions)
        closed  = result.get("closed", [])
        errors  = result.get("errors", [])
        msg_txt = result.get("message", "")
        if msg_txt:
            html = f"✅ {msg_txt}"
        else:
            closed_str = ", ".join(t.replace("-USDT-SWAP","") for t in closed) or "none"
            err_str    = "\n".join(errors) if errors else ""
            html = (
                f"<b>Close All Result</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"✅ <b>Closed:</b> {closed_str}\n"
            )
            if err_str:
                html += f"❌ <b>Errors:</b>\n<code>{err_str}</code>"
        buttons = STATUS_BUTTONS
    elif intent.startswith("close_ask:"):
        inst_id = intent[len("close_ask:"):]
        html    = await asyncio.to_thread(_fmt_close_confirm, inst_id)
        sym     = inst_id.replace("-USDT-SWAP", "")
        buttons = [
            [
                {"text": f"✅ Yes, close {sym}", "callback_data": f"close_confirm:{inst_id}"},
                {"text": "❌ Cancel",             "callback_data": "positions"},
            ]
        ]
    elif intent.startswith("close_confirm:"):
        inst_id = intent[len("close_confirm:"):]
        result  = await asyncio.to_thread(_close_position, inst_id)
        sym     = inst_id.replace("-USDT-SWAP", "")
        if result.get("ok"):
            pnl_str = f"{result['pnl_pct']:+.2f}%" if result.get("pnl_pct") is not None else ""
            html = (
                f"✅ <b>Closed {sym}</b>\n"
                f"Order ID: <code>{result.get('order_id','?')}</code>\n"
                f"Mark price: <code>${result.get('mark_price', 0):.4g}</code>\n"
                f"P&amp;L: <code>{pnl_str}</code>"
            )
        else:
            html = f"❌ <b>Failed to close {sym}</b>\n<code>{result.get('error','unknown error')}</code>"
        buttons = STATUS_BUTTONS
    elif intent == "help":
        html, buttons = _fmt_help(), NAV_BUTTONS
    else:
        html, buttons = _fmt_help(), NAV_BUTTONS

    # Truncate to Telegram's 4096 char limit
    if len(html) > 4000:
        html = html[:3960] + "\n<i>… (truncated)</i>"

    if message_id:
        await _edit(token, chat_id, message_id, html, buttons)
    else:
        await _send(token, chat_id, html, buttons)


async def _handle_message(token: str, allowed_chat_id: str, chat_id: str, text: str):
    """Handle incoming text messages."""
    cid = str(chat_id)
    if cid != str(allowed_chat_id):
        logger.warning(f"Telegram: unauthorized chat {cid} ignored.")
        return

    text = (text or "").strip()

    # Handle parameterized /close TICKER before general intent dispatch
    tl = text.lower()
    if tl.startswith("/close ") and len(text.split()) >= 2:
        ticker = text.split()[1].upper()
        if not ticker.endswith("-USDT-SWAP"):
            ticker += "-USDT-SWAP"
        await _dispatch_intent(token, cid, f"close_ask:{ticker}")
        return
    if tl in ("/closeall", "/close_all"):
        await _dispatch_intent(token, cid, "closeall_ask")
        return

    intent = _parse_intent(text) or "help"

    # For data-fetching commands, show a loading placeholder first
    slow_intents = {"status", "trades", "positions", "signals", "stats", "week",
                    "regime", "watchlist", "health", "lessons", "fear", "state"}
    msg_id = None
    if intent in slow_intents:
        msg_id = await _send_loading(token, cid)

    await _dispatch_intent(token, cid, intent, message_id=msg_id)


async def _handle_callback(token: str, allowed_chat_id: str, callback_query: dict):
    """Handle inline button presses."""
    cid = str(callback_query.get("message", {}).get("chat", {}).get("id", ""))
    if cid != str(allowed_chat_id):
        return

    callback_id = callback_query.get("id", "")
    message_id = callback_query.get("message", {}).get("message_id")
    data = callback_query.get("data", "help")

    await _dispatch_intent(token, cid, data, message_id=message_id, callback_id=callback_id)


# ------------------------------------------------------------------
# Main polling loop
# ------------------------------------------------------------------

async def run_telegram_bot(token: str, chat_id: str):
    """
    Long-poll Telegram for messages and callback queries.
    Runs forever as an asyncio task. Silently retries on errors.
    """
    if not token or not chat_id:
        logger.info("Telegram bot: no token/chat_id configured — skipping.")
        return

    logger.info(f"Telegram bot: polling started (chat_id={chat_id})")

    # Startup greeting with full menu
    try:
        await _send(
            token, chat_id,
            "<b>🤖 Cynosure is online</b>\n"
            "Tap a button or type a command to get started.",
            NAV_BUTTONS,
        )
    except Exception as e:
        logger.warning(f"Telegram bot: greeting failed: {e}")

    _POLL_TIMEOUT = 30   # Telegram server holds connection this long (seconds)
    _HTTP_TIMEOUT = 45   # aiohttp total timeout — must exceed _POLL_TIMEOUT

    offset = 0
    while True:
        try:
            result = await _tg_get(token, "getUpdates", {
                "offset": offset,
                "timeout": _POLL_TIMEOUT,
                "allowed_updates": ["message", "callback_query"],
            }, timeout=_HTTP_TIMEOUT)

            if not isinstance(result, dict):
                logger.warning(f"Telegram bot: unexpected response type {type(result).__name__}. Retrying in 5s.")
                await asyncio.sleep(5)
                continue

            if not result.get("ok"):
                desc = result.get("description", "unknown error")
                code = result.get("error_code", "?")
                logger.warning(f"Telegram bot: API error {code} — {desc}. Retrying in 10s.")
                await asyncio.sleep(10)
                continue

            for update in result.get("result", []):
                offset = update["update_id"] + 1

                if "message" in update:
                    msg = update["message"]
                    incoming_cid = str(msg.get("chat", {}).get("id", ""))
                    text = msg.get("text", "")
                    if text:
                        asyncio.create_task(
                            _handle_message(token, chat_id, incoming_cid, text)
                        )

                elif "callback_query" in update:
                    asyncio.create_task(
                        _handle_callback(token, chat_id, update["callback_query"])
                    )

        except asyncio.CancelledError:
            logger.info("Telegram bot: cancelled.")
            return
        except Exception as e:
            err_name = type(e).__name__
            err_msg = str(e) or "(no message)"
            logger.warning(f"Telegram bot: polling error — {err_name}: {err_msg}. Retrying in 5s.")
            await asyncio.sleep(5)
