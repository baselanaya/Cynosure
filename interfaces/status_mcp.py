"""
Cynosure Status MCP Server

Exposes trading system status to OpenClaw (and therefore Telegram).
OpenClaw calls these tools when users ask questions like:
  "What's my portfolio doing?"
  "How many trades today?"
  "Are we in profit?"
  "Halt trading immediately."

Run standalone for testing:
    python status_mcp.py
"""

import os
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from datetime import date

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

import db
from halt import is_halted as _is_halted, set_halt as _set_halt

server = Server("cynosure-status")


# ------------------------------------------------------------------
# Tool definitions
# ------------------------------------------------------------------

@server.list_tools()
async def list_tools() -> list[Tool]:
    return [
        Tool(
            name="get_portfolio_status",
            description=(
                "Get the current portfolio value, cash balance, open positions, "
                "and today's P&L. Use this when the user asks about their portfolio, "
                "account balance, or current holdings."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="get_today_trades",
            description=(
                "Get all trades executed today with their reasoning. "
                "Use this when the user asks what trades were made, why, or how confident the agent was."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "last_n": {
                        "type": "integer",
                        "description": "Number of most recent trades to return (default 10)",
                        "default": 10,
                    }
                },
            },
        ),
        Tool(
            name="get_risk_status",
            description=(
                "Get the current risk engine status: whether trading is halted, "
                "how many trades remain for today, and the daily loss status."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="get_watchlist",
            description="Get the current watchlist of tickers being monitored.",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="halt_trading",
            description=(
                "Immediately halt all trading. The agent will not execute any new orders "
                "until trading is resumed. Only use this when the user gives a clear, "
                "explicit instruction to halt (e.g. 'halt trading', 'stop all trades', "
                "'pause the bot'). Do NOT infer a halt from vague requests like "
                "'slow down' or 'be careful'. Requires confirm='HALT' to execute."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "confirm": {
                        "type": "string",
                        "description": "Must be exactly 'HALT' to confirm the action.",
                    }
                },
                "required": ["confirm"],
            },
        ),
        Tool(
            name="resume_trading",
            description=(
                "Resume trading after a halt. Only do this if the user explicitly "
                "confirms they want to resume."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="get_system_health",
            description=(
                "Check whether Cynosure is running, when it last ran an analysis, "
                "and whether all MCP servers are expected to be online."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="get_weekly_report",
            description=(
                "Get a full weekly performance summary: trades, win rate, P&L, "
                "best and worst trades, and live-readiness status."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="check_live_readiness",
            description=(
                "Check whether the system has earned enough paper trading history "
                "to be considered for live trading (win rate, Sharpe, drawdown, days)."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="get_performance_stats",
            description="Get aggregated performance statistics for the last 30 days.",
            inputSchema={
                "type": "object",
                "properties": {
                    "days": {
                        "type": "integer",
                        "description": "Number of calendar days to look back (default 30)",
                        "default": 30,
                    }
                },
            },
        ),
    ]


# ------------------------------------------------------------------
# Tool handlers
# ------------------------------------------------------------------

@server.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    result = _dispatch(name, arguments)
    return [TextContent(type="text", text=result)]


def _dispatch(name: str, arguments: dict) -> str:
    if name == "get_portfolio_status":
        return _get_portfolio_status()
    elif name == "get_today_trades":
        return _get_today_trades(arguments.get("last_n", 10))
    elif name == "get_risk_status":
        return _get_risk_status()
    elif name == "get_watchlist":
        return _get_watchlist()
    elif name == "halt_trading":
        return _halt_trading(arguments.get("confirm", ""))
    elif name == "resume_trading":
        return _resume_trading()
    elif name == "get_system_health":
        return _get_system_health()
    elif name == "get_weekly_report":
        return _get_weekly_report()
    elif name == "check_live_readiness":
        return _check_live_readiness()
    elif name == "get_performance_stats":
        return _get_performance_stats(arguments.get("days", 30))
    else:
        return f"Unknown tool: {name}"


def _get_portfolio_status() -> str:
    latest = db.get_latest_performance()
    positions = db.get_positions()
    stats = db.get_performance_stats(days=1)

    value = latest.get("portfolio_value", 0) or 0
    cash = latest.get("cash", 0) or 0
    pnl = stats.get("avg_daily_pnl", 0)
    updated = latest.get("date", "unknown")

    lines = [
        f"Portfolio Value:  ${value:,.2f}",
        f"Cash Available:   ${cash:,.2f}",
        f"Today's P&L:      {pnl:+.2f}%",
        f"Open Positions:   {len(positions)}",
        f"Last Updated:     {updated}",
    ]

    if positions:
        lines.append("\nPositions:")
        for pos in positions:
            sym = pos.get("ticker", "?")
            qty = pos.get("qty", "?")
            market_val = pos.get("market_value", "?")
            unrealized = pos.get("unrealized_plpc")
            unrealized_str = f"  ({float(unrealized)*100:+.1f}%)" if unrealized else ""
            lines.append(f"  {sym}: {qty} shares — ${market_val}{unrealized_str}")

    return "\n".join(lines)


def _get_today_trades(last_n: int = 10) -> str:
    today_trades = db.get_today_trades()[:last_n]
    today = str(date.today())

    if not today_trades:
        return f"No trades executed today ({today})."

    lines = [f"Trades today: {len(today_trades)}\n"]
    for i, t in enumerate(today_trades, 1):
        lines.append(
            f"{i}. {t.get('action')} {t.get('ticker')} — "
            f"${t.get('notional') or (str(t.get('quantity', '?')) + ' shares')} "
            f"| Confidence: {float(t.get('confidence', 0)):.0%} "
            f"| Signals: {t.get('signals_aligned', '?')}"
        )
        reasoning = t.get("reasoning", "")
        if reasoning:
            lines.append(f"   Reason: {reasoning[:200]}{'...' if len(reasoning) > 200 else ''}")
        lines.append("")

    return "\n".join(lines)


def _get_risk_status() -> str:
    halted = _is_halted()
    today_trades = db.get_today_trades()
    stats = db.get_performance_stats(days=1)
    pnl = stats.get("avg_daily_pnl", 0.0)

    lines = [
        f"Trading Halted:   {'YES' if halted else 'No'}",
        f"Trades Today:     {len(today_trades)}",
        f"Daily P&L:        {pnl:+.2f}%",
        f"Date:             {date.today()}",
    ]
    if halted:
        lines.append("\nTrading was manually halted. Use resume_trading to re-enable.")
    elif pnl <= -2.0:
        lines.append("\nWARNING: Approaching daily loss limit (-2%).")
    return "\n".join(lines)


def _get_weekly_report() -> str:
    summary = db.get_weekly_summary()
    lines = [
        f"Weekly Performance Report ({date.today()})",
        f"  Trading days:  {summary.get('trading_days', 0)}",
        f"  Total trades:  {summary.get('trade_count', 0)}",
        f"  Win rate:      {summary.get('win_rate', 0):.1%} ({summary.get('win_count', 0)} wins)",
        f"  Weekly P&L:    {summary.get('weekly_pnl_pct', 0):+.2f}%",
    ]
    best = summary.get("best_trade")
    if best:
        lines.append(f"  Best trade:    {best.get('ticker')} {best.get('action')} ({best.get('pnl_pct', 0):+.2f}%)")
    worst = summary.get("worst_trade")
    if worst:
        lines.append(f"  Worst trade:   {worst.get('ticker')} {worst.get('action')} ({worst.get('pnl_pct', 0):+.2f}%)")
    return "\n".join(lines)


def _check_live_readiness() -> str:
    from risk.rules import check_live_readiness
    ready, issues = check_live_readiness()
    stats = db.get_performance_stats(days=90)
    lines = [
        "Live Trading Readiness Check:",
        f"  Trading days:  {stats.get('trading_days', 0)} (need 20)",
        f"  Win rate:      {stats.get('win_rate', 0):.1%} (need 52%)",
        f"  Sharpe ratio:  {stats.get('sharpe_ratio', 0):.2f} (need 0.8)",
        f"  Total trades:  {stats.get('total_trades', 0)} (need 30)",
        "",
        "Result: READY" if ready else f"Result: NOT READY ({len(issues)} issues)",
    ]
    if not ready:
        for issue in issues:
            lines.append(f"  - {issue}")
    return "\n".join(lines)


def _get_performance_stats(days: int = 30) -> str:
    stats = db.get_performance_stats(days=days)
    lines = [
        f"Performance stats (last {days} days):",
        f"  Win rate:      {stats.get('win_rate', 0):.1%}",
        f"  Sharpe ratio:  {stats.get('sharpe_ratio', 0):.2f}",
        f"  Max drawdown:  {stats.get('max_drawdown', 0):.1f}%",
        f"  Avg daily P&L: {stats.get('avg_daily_pnl', 0):+.2f}%",
        f"  Total trades:  {stats.get('total_trades', 0)}",
        f"  Closed trades: {stats.get('closed_trades', 0)}",
        f"  Trading days:  {stats.get('trading_days', 0)}",
    ]
    return "\n".join(lines)


def _get_watchlist() -> str:
    # Try to read from config.yaml
    try:
        import yaml
        if os.path.exists("config.yaml"):
            with open("config.yaml") as f:
                cfg = yaml.safe_load(f)
            watchlist = cfg.get("watchlist", [])
            mode = cfg.get("goals", {}).get("mode", "unknown")
            return f"Mode: {mode.upper()}\nWatchlist ({len(watchlist)} tickers):\n" + "\n".join(f"  • {t}" for t in watchlist)
    except Exception:
        pass
    return "Could not read watchlist from config.yaml."


def _halt_trading(confirm: str = "") -> str:
    if confirm != "HALT":
        return (
            "Halt not executed — confirmation required. "
            "To halt trading, explicitly pass confirm='HALT'."
        )
    _set_halt(True)
    return "Trading HALTED. The agent will not execute any new orders. Send 'resume trading' to re-enable."


def _resume_trading() -> str:
    if not _is_halted():
        return "Trading is already active — no halt was in place."
    _set_halt(False)
    return "Trading RESUMED. The agent will execute orders on the next analysis cycle."


def _get_system_health() -> str:
    positions = db.get_positions()
    trades_today = db.get_today_trades()
    halted = _is_halted()

    last_updated = positions[0].get("updated_at", "never") if positions else "never"
    db_exists = os.path.exists(db.DB_PATH)

    lines = [
        "Cynosure System Health",
        f"  Status:         {'HALTED' if halted else 'Running'}",
        f"  Last portfolio sync: {last_updated}",
        f"  Trades today:   {len(trades_today)}",
        f"  Database:       {'OK' if db_exists else 'Missing'}",
        f"  Memory dir:     {'OK' if os.path.isdir('memory') else 'Missing'}",
    ]
    return "\n".join(lines)


# ------------------------------------------------------------------
# Entry point
# ------------------------------------------------------------------

async def main():
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
