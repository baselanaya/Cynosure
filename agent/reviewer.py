"""
Cynosure Reviewer — daily and weekly performance review routines.

These run on a schedule (daily at midnight UTC, weekly on Sundays) and
generate LLM-produced critiques, lessons, and summaries.
"""

import asyncio
import logging
from typing import Callable, Awaitable

import ollama

import db
from storage.memory import Memory

logger = logging.getLogger("cynosure.agent")


async def run_daily_review(
    portfolio_value: float,
    regime_str: str,
    memory: Memory,
    config,
    notify_fn: Callable[[str], Awaitable[None]],
):
    """Runs once per day: summarize, generate lessons, record to DB."""
    logger.info("── daily review ──")
    memory.update_pnl(portfolio_value)
    summary = memory.get_daily_summary()
    trades = summary.get("trades", [])
    pnl = summary.get("pnl_pct", 0.0)

    db.record_daily_performance(
        portfolio_value=portfolio_value,
        cash=memory.get_portfolio().get("cash", 0.0),
        daily_pnl_pct=pnl,
        regime=regime_str,
    )

    logger.info(f"daily | trades={len(trades)} | pnl={pnl:+.2f}%")

    if trades:
        await _generate_daily_lessons(trades, config, memory, notify_fn)


async def run_weekly_reflection(
    config,
    memory: Memory,
    notify_fn: Callable[[str], Awaitable[None]],
):
    """
    Weekly LLM reflection job: reviews the last 7 days of trades and generates
    a natural-language critique of decision quality, patterns, and suggestions.
    Stores the critique in memory lessons and sends via Telegram.
    Research shows this kind of reflection loop improves subsequent decisions.
    """
    logger.info("── weekly reflection ──")
    stats = db.get_performance_stats(days=7)
    trades = db.get_recent_trades_full(days=7)

    if not trades or len(trades) < 3:
        logger.info("weekly skip | <3 trades in 7d")
        return

    wins = [t for t in trades if (t.get("pnl_pct") or 0) > 0]
    losses = [t for t in trades if (t.get("pnl_pct") or 0) <= 0]

    trade_lines = []
    for t in trades[-20:]:  # last 20 trades max to stay within context
        pnl = t.get("pnl_pct", 0) or 0
        sign = "+" if pnl > 0 else ""
        trade_lines.append(
            f"  {t.get('ticker','?')} | {t.get('action','?')} | "
            f"{sign}{pnl:.2f}% | conf={t.get('confidence',0):.2f} | "
            f"reason: {str(t.get('reasoning',''))[:80]}"
        )

    trades_block = "\n".join(trade_lines)
    prompt = (
        f"You are reviewing the last 7 days of trading by an autonomous AI crypto trading system.\n\n"
        f"Performance:\n"
        f"  Win rate: {stats.get('win_rate', 0):.0%} ({len(wins)}W / {len(losses)}L)\n"
        f"  Sharpe: {stats.get('sharpe_ratio', 0):.2f}\n"
        f"  Max drawdown: {stats.get('max_drawdown', 0):.1f}%\n\n"
        f"Recent trades:\n{trades_block}\n\n"
        f"Tasks:\n"
        f"1. Identify 2-3 systematic errors or decision patterns that hurt performance.\n"
        f"2. Identify 1-2 things the system did well.\n"
        f"3. Give 3 concrete, actionable lessons for next week in bullet form.\n"
        f"Keep the entire response under 250 words. Be specific, not generic."
    )

    try:
        response = await asyncio.to_thread(
            ollama.generate,
            model=config.llm.model,
            prompt=prompt,
            options={
                "temperature": 0.4,
                "num_predict": 400,
                "num_ctx": 2048,
            },
        )
        critique = response.get("response", "").strip() if isinstance(response, dict) else str(response).strip()
        if critique:
            logger.info(f"weekly reflection:\n{critique}")
            memory.record_lesson(f"[Weekly Reflection] {critique[:500]}")
            await notify_fn(f"Weekly Trading Reflection\n\n{critique[:800]}")
    except Exception as e:
        logger.warning(f"Weekly reflection LLM call failed (non-fatal): {e}")


async def _generate_daily_lessons(
    trades: list[dict],
    config,
    memory: Memory,
    notify_fn: Callable[[str], Awaitable[None]],
):
    """LLM-generated lessons from today's trades. Called from run_daily_review."""
    if not trades:
        return
    trade_summary = "\n".join(
        f"  {t.get('action')} {t.get('ticker')} "
        f"confidence={float(t.get('confidence') or 0):.0%} | "
        f"outcome={t.get('outcome', 'open')} pnl={t.get('pnl_pct', 'TBD')}"
        for t in trades[:10]
    )
    messages = [
        {
            "role": "system",
            "content": (
                "You are a crypto trading coach reviewing today's AI trading decisions on OKX perpetual swaps. "
                "Extract 2–3 concise, actionable lessons. "
                "Format each as a single sentence starting with an action verb."
            ),
        },
        {
            "role": "user",
            "content": f"Today's trades:\n{trade_summary}\n\nWhat should the agent do differently?",
        },
    ]
    try:
        response = await asyncio.to_thread(
            ollama.chat,
            model=config.llm.model,
            messages=messages,
            think=config.llm.think,
            options={"temperature": 0.4, "num_ctx": config.llm.num_ctx, "num_predict": 300},
        )
        lessons_text = response["message"].get("content", "")
        for line in lessons_text.strip().split("\n"):
            line = line.strip().lstrip("-•123456789. ")
            if len(line) > 20:
                memory.record_lesson(line)
        logger.info("Lessons generated and stored.")
    except Exception as e:
        logger.warning(f"Lesson generation failed: {e}")


async def run_session_open(config, memory, notify_fn, risk, refresh_portfolio_fn, regime=None):
    """Runs at startup and after each daily review: sync portfolio, apply regime."""
    from analysis.regime import MarketRegime
    logger.info("── session open ──")

    portfolio = await refresh_portfolio_fn()
    flag = str(config.apis.get("okx", {}).get("flag", "1"))
    mode_label = "🔴 LIVE" if flag == "0" else "🟡 DEMO"
    value = portfolio.get("value", 0)
    cash = portfolio.get("cash", 0)
    positions = list(portfolio.get("positions", {}).keys())

    balance_line = (
        f"💰 Portfolio: <code>${value:.2f}</code> | Cash: <code>${cash:.2f}</code>"
        if value > 0
        else
        "⚠️ <b>Portfolio: $0.00</b> — funds may be in Funding Account.\n"
        "   OKX → Assets → Transfer USDT to <b>Unified Trading Account</b>"
    )

    await notify_fn(
        f"<b>[Cynosure {mode_label}] Session open</b>\n"
        f"{balance_line}\n"
        f"📌 Positions: {', '.join(p.replace('-USDT-SWAP','') for p in positions) or 'none'}\n"
        f"👁 Watchlist: {', '.join(t.replace('-USDT-SWAP','') for t in config.watchlist)}\n"
        f"🛡 Risk: pos={config.risk.max_position_size_pct}% | "
        f"loss_limit={config.risk.daily_loss_limit_pct}% | "
        f"trades={config.risk.max_daily_trades}/day | "
        f"leverage={config.risk.max_leverage}x\n"
        f"🌡 Regime: {regime.regime.value.upper() if regime else 'unknown'}"
    )
    memory.update_portfolio(
        value=portfolio.get("value", 0.0),
        cash=portfolio.get("cash", 0.0),
        positions=portfolio.get("positions", {}),
    )

    if regime:
        if regime.regime == MarketRegime.EXTREME_FEAR:
            risk.halt("Extreme fear regime — no new entries.")
        else:
            if risk.trading_halted and "Extreme fear" in risk.halt_reason:
                risk.resume()
                logger.info("regime improved | trading resumed")
