"""
Cynosure Agent — thin orchestrator.

Per-instrument flow:
  1. data_gatherer.gather() — parallel fetch + HFT expert pipeline → MarketBrief
     - technical_expert: EMA/RSI/MACD/OFI/RV/VWAP/toxicity across 15m, 1H, 4H
     - forecaster: TimesFM directional price forecast
     - orderbook_expert: L2 imbalance + whale wall detection
  2. _run_synthesis() — single LLM call (no tool access), schema-enforced JSON decision
  3. Risk engine validates (checks + Kelly sizing + regime override)
  4. Execute via OKX MCP (market + OCO algo stop/TP orders)
  5. Log to SQLite + vector memory

Heavy logic lives in focused submodules:
  - agent.analyzer       — analyze_ticker, process_instrument, ATR stops
  - agent.synthesis      — LLM synthesis, ensemble check, devil's advocate
  - agent.position_monitor — breakeven, trailing stop, stale exit
  - agent.executor       — order placement, portfolio refresh
  - agent.reviewer       — daily/weekly review, session open
"""

import logging
from datetime import datetime, timezone
from typing import Optional

import db
from storage import memory_vector
from config import Config
from constellation import Constellation
from storage.memory import Memory
from prompts.trading_system import build_system_prompt, build_performance_suffix
from analysis.regime import RegimeConfig
from risk.calibration import get_calibrator
from risk.correlation import fetch_returns_for_correlation
from risk.rules import RiskEngine, TradeProposal
from utils import write_agent_state

logger = logging.getLogger("cynosure.agent")


class CynosureAgent:
    def __init__(self, config: Config, constellation: Constellation, memory: Memory):
        self.config = config
        self.constellation = constellation
        self.memory = memory
        self.risk = RiskEngine(config.risk)
        self.system_prompt = build_system_prompt(config)
        self._current_regime: Optional[RegimeConfig] = None
        self._regime_mult_current: float = 1.0
        self._calibrator = get_calibrator()
        self._position_meta, self._trail_high = db.load_position_meta()
        self._cycle_count = 0
        self._margin_ratio: float = 0.0
        self._halt_notified: bool = False
        self._last_sold: dict[str, float] = db.load_last_sold()

    async def _notify(self, message: str):
        """Send a Telegram alert. Non-blocking — failures are logged but not raised."""
        from monitoring.watchdog import send_telegram_alert
        wd = self.config.watchdog
        if wd.telegram_token and wd.telegram_chat_id:
            try:
                await send_telegram_alert(message, wd.telegram_token, wd.telegram_chat_id)
            except Exception as e:
                logger.warning(f"Telegram notification failed (non-fatal): {e}")

    # ------------------------------------------------------------------
    # Scheduler callbacks
    # ------------------------------------------------------------------

    async def run_session_open(self, regime: Optional[RegimeConfig] = None):
        """Runs at startup and after each daily review: sync portfolio, apply regime."""
        self._current_regime = regime
        from agent.reviewer import run_session_open as _open
        await _open(self.config, self.memory, self._notify, self.risk, self._refresh_portfolio, regime)

    async def run_analysis_cycle(self, watchlist: list[str]):
        """Runs every N minutes across all watchlist instruments."""
        from agent.analyzer import process_instrument
        self._cycle_count += 1
        logger.info(f"analyzing | instruments=[cyan]{len(watchlist)}[/cyan]")

        try:
            stats_7d = db.get_performance_stats(days=7)
            perf_suffix = build_performance_suffix(stats_7d)
            self.system_prompt = build_system_prompt(self.config, perf_suffix)
        except Exception as e:
            logger.debug(f"Performance suffix update failed (non-fatal): {e}")

        portfolio = await self._refresh_portfolio()
        portfolio_value = portfolio.get("value", 0.0)
        open_positions = len(portfolio.get("positions", {}))

        self.memory.update_pnl(portfolio_value)
        pnl_pct = self.memory.get_daily_pnl_pct()
        self.risk.update_daily_pnl(pnl_pct)

        margin_ratio = getattr(self, "_margin_ratio", 0)
        if 0 < margin_ratio < 1.20 and not self.risk.trading_halted:
            self.risk.halt(f"Margin ratio {margin_ratio:.2f} below 1.20 — liquidation risk.")
            await self._notify(
                f"⚠️ [MARGIN ALERT] Margin ratio: {margin_ratio:.2f}\n"
                f"Trading halted to prevent liquidation cascade.\n"
                f"Reduce positions immediately on OKX."
            )

        if portfolio_value >= 50.0:
            self.risk.check_consecutive_losses()

        if self.risk.trading_halted:
            logger.warning(f"halted | {self.risk.halt_reason} | skipping cycle")
            if not getattr(self, "_halt_notified", False):
                self._halt_notified = True
                await self._notify(
                    f"[TRADING HALTED]\nReason: {self.risk.halt_reason}\n"
                    f"P&L today: {pnl_pct:.2f}%\n"
                    f"No new orders will be placed. Send /resume in Telegram to re-enable."
                )
            return
        else:
            self._halt_notified = False

        regime = self._current_regime
        regime_threshold = regime.confidence_threshold if regime else None
        target_mult = regime.position_size_multiplier if regime else 1.0
        self._regime_mult_current = self._regime_mult_current * 0.6 + target_mult * 0.4
        regime_size_mult = self._regime_mult_current
        allow_new_longs = regime.allow_new_longs if regime else True
        vol_kelly_mult = getattr(regime, "vol_kelly_mult", 1.0) if regime else 1.0

        await self._run_position_monitor(portfolio)

        open_pos = portfolio.get("positions", {})
        total_unreal_pnl_usdt = sum(
            float(p.get("unrealized_pnl_usdt", 0) or 0) for p in open_pos.values()
        )
        if pnl_pct < -0.05:
            logger.warning(
                f"Zero-loss gate [realized]: daily P&L={pnl_pct:+.2f}%"
                f" — blocking new BUYs until equity recovers"
            )
            allow_new_longs = False
        elif open_pos and total_unreal_pnl_usdt < -0.30:
            logger.warning(
                f"Zero-loss gate [unrealized]: open P&L=${total_unreal_pnl_usdt:+.2f}"
                f" — blocking new BUYs until positions recover"
            )
            allow_new_longs = False

        watchlist_snapshot = list(watchlist)
        current_positions = list(portfolio.get("positions", {}).keys())
        if current_positions:
            all_instruments = list(set(current_positions + watchlist_snapshot))
            returns_data = await fetch_returns_for_correlation(all_instruments, self.constellation)
        else:
            returns_data = {}

        for i, inst_id in enumerate(watchlist_snapshot):
            if self.risk.daily_trades >= self.config.risk.max_daily_trades:
                logger.info(
                    f"trade limit | {self.config.risk.max_daily_trades} reached"
                    f" | skipping {len(watchlist_snapshot) - i} remaining"
                )
                break
            if not self.risk.acquire_ticker_lock(inst_id):
                logger.debug(f"[{inst_id}] Analysis already in progress — skipping.")
                continue
            updated = await process_instrument(
                self, i, inst_id, len(watchlist_snapshot),
                portfolio, portfolio_value, open_positions,
                returns_data, regime_size_mult, vol_kelly_mult,
                allow_new_longs, regime_threshold, regime,
            )
            if updated is not None:
                portfolio, portfolio_value, open_positions = updated

        risk_status = self.risk.status()
        pnl = risk_status["daily_pnl_pct"]
        unreal = portfolio.get("unrealized_pnl_usdt", 0.0)
        unreal_sign = "+" if unreal >= 0 else ""
        logger.info(
            f"cycle done | trades=[cyan]{risk_status['daily_trades']}/{risk_status['max_daily_trades']}[/cyan]"
            f" | daily pnl={pnl:+.2f}% | open positions P&L={unreal_sign}${unreal:.2f}"
        )
        write_agent_state("idle", last_cycle=datetime.now(timezone.utc).isoformat(), trades_today=risk_status['daily_trades'])

    async def run_daily_review(self, portfolio_value: float, regime_str: str = "unknown"):
        from agent.reviewer import run_daily_review as _review
        await _review(portfolio_value, regime_str, self.memory, self.config, self._notify)

    async def run_weekly_reflection(self):
        from agent.reviewer import run_weekly_reflection as _reflect
        await _reflect(self.config, self.memory, self._notify)

    # ------------------------------------------------------------------
    # Position Monitor
    # ------------------------------------------------------------------

    async def _run_position_monitor(self, portfolio: dict):
        from agent.position_monitor import run_position_monitor
        await run_position_monitor(
            portfolio, self._position_meta, self._trail_high,
            self.config, self.constellation, self.risk, self._notify,
            self._safe_call_tool,
        )

    # ------------------------------------------------------------------
    # Analysis pipeline (delegates to analyzer)
    # ------------------------------------------------------------------

    async def _analyze_ticker(
        self, inst_id: str, portfolio: dict, regime: Optional[RegimeConfig]
    ) -> Optional[TradeProposal]:
        from agent.analyzer import analyze_ticker
        return await analyze_ticker(
            inst_id, portfolio, regime,
            self.config, self.memory, self.constellation,
            self.system_prompt, self.risk, self._calibrator,
        )

    async def _run_synthesis(self, inst_id, brief, portfolio, regime, past_context="", lessons_text="", asset_class=None):
        from agent.synthesis import run_synthesis
        return await run_synthesis(
            inst_id, brief, portfolio, regime, past_context, lessons_text,
            self.config, self.constellation, self.system_prompt, self.memory,
            asset_class=asset_class,
        )

    async def _run_ensemble_check(self, inst_id: str, proposal: TradeProposal) -> TradeProposal:
        from agent.synthesis import run_ensemble_check
        return await run_ensemble_check(inst_id, proposal, self.config)

    async def _run_devils_advocate(self, inst_id: str, brief: str, proposal: TradeProposal) -> TradeProposal:
        from agent.synthesis import run_devils_advocate
        return await run_devils_advocate(inst_id, brief, proposal, self.config)

    # ------------------------------------------------------------------
    # Execution delegates
    # ------------------------------------------------------------------

    async def _execute_trade(
        self, proposal: TradeProposal, current_price: float, portfolio: dict | None = None
    ) -> int:
        from agent.executor import execute_trade
        return await execute_trade(
            proposal.ticker, proposal, current_price, portfolio,
            self._position_meta, self._trail_high, self._last_sold,
            self.risk, self.config, self.constellation, self.memory,
            self._notify, self._refresh_portfolio,
        )

    async def _generate_daily_lessons(self, trades: list[dict]):
        from agent.reviewer import _generate_daily_lessons as _lessons
        await _lessons(trades, self.config, self.memory, self._notify)

    async def _refresh_portfolio(self) -> dict:
        from agent.executor import refresh_portfolio
        portfolio, margin_ratio = await refresh_portfolio(
            self.constellation, self.memory, self._notify
        )
        self._margin_ratio = margin_ratio
        return portfolio

    async def _get_current_price(self, inst_id: str, side: str = "mid") -> float:
        from agent.executor import get_current_price
        return await get_current_price(inst_id, self.constellation, side)

    async def _get_position_contracts(self, inst_id: str) -> float:
        from agent.executor import get_position_contracts
        return await get_position_contracts(inst_id, self.constellation)

    async def _safe_call_tool(self, tool_name: str, args: dict) -> dict:
        from agent.executor import safe_call_tool
        return await safe_call_tool(tool_name, args, self.constellation)
