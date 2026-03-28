"""
Cynosure Analyzer — per-ticker analysis pipeline and cycle orchestration.

Includes:
  - analyze_ticker:      full pipeline: data_gatherer → gates → synthesis
  - process_instrument:  single instrument processing extracted from run_analysis_cycle
  - _atr_stops:          volatility-adjusted TP/SL computation
  - _count_bullish_signals: deterministic signal count (replaces LLM self-report)
  - _is_stock_perp / _is_non_crypto: instrument classification helpers
"""

import logging
from datetime import datetime, timezone
from typing import Optional

from analysis import data_gatherer
from analysis.asset_profile import AssetClass, get_asset_class
from analysis.regime import RegimeConfig
from risk.rules import TradeProposal, compute_signal_strength, ev_check
from risk.correlation import check_correlation
from storage import memory_vector
from utils import write_agent_state

logger = logging.getLogger("cynosure.agent")


# ---------------------------------------------------------------------------
# Instrument classification — thin wrappers around asset_profile
# ---------------------------------------------------------------------------

def _is_stock_perp(inst_id: str) -> bool:
    return get_asset_class(inst_id) == AssetClass.STOCK


def _is_non_crypto(inst_id: str) -> bool:
    return get_asset_class(inst_id) != AssetClass.CRYPTO


# ---------------------------------------------------------------------------
# Computation helpers
# ---------------------------------------------------------------------------

def _atr_stops(
    atr_pct: float,
    signal_strength: float = 0.5,
    kelly_edge: float = 0.05,
) -> tuple[float, float]:
    """
    Volatility-adjusted, Kelly-informed TP/SL.

    - Stop: ATR-based, scaled by signal strength (stronger signal → tighter stop)
    - TP: ATR-based, scaled by Kelly edge (higher edge → more aggressive target)
    - R:R: Dynamic 1.8–3.0x based on signal quality

    signal_strength: 0.0–1.0 from compute_signal_strength()
    kelly_edge: 0.0–0.25 from RiskEngine.kelly_edge()
    """
    if atr_pct < 0.3:
        stop_mult, tp_mult = 1.5, 3.5
    elif atr_pct < 0.8:
        stop_mult, tp_mult = 2.0, 4.5
    elif atr_pct < 1.5:
        stop_mult, tp_mult = 2.5, 5.0
    else:
        stop_mult, tp_mult = 3.0, 5.5

    stop_scale = 1.3 - 0.45 * signal_strength
    stop = atr_pct * stop_mult * stop_scale

    tp_scale = 1.0 + kelly_edge * 2.0
    tp = atr_pct * tp_mult * tp_scale

    stop = max(1.0, min(stop, 8.0))
    min_rr = 1.8 + signal_strength * 1.2
    tp = max(stop * min_rr, tp)

    return round(stop, 2), round(tp, 2)


def _count_bullish_signals(tf_signals: list, dominant_direction: str) -> int:
    """
    Deterministic replacement for LLM-reported signals_aligned.

    Counts per-TF sub-signals that agree with dominant_direction across
    5 indicators × 3 timeframes = max 15.
    """
    if not tf_signals or dominant_direction in ("neutral", "mixed", ""):
        return 0
    is_bull = dominant_direction == "bullish"
    count = 0
    for sig in tf_signals:
        if sig.ema_alignment == dominant_direction:
            count += 1
        if sig.macd_signal == dominant_direction:
            count += 1
        if is_bull and sig.rsi < 45:
            count += 1
        elif not is_bull and sig.rsi > 55:
            count += 1
        if is_bull and sig.ofi > 0.05:
            count += 1
        elif not is_bull and sig.ofi < -0.05:
            count += 1
        if sig.supertrend == dominant_direction:
            count += 1
    return count


# ---------------------------------------------------------------------------
# Core analysis pipeline
# ---------------------------------------------------------------------------

async def analyze_ticker(
    inst_id: str,
    portfolio: dict,
    regime: Optional[RegimeConfig],
    config,
    memory,
    constellation,
    system_prompt: str,
    risk,
    calibrator,
) -> Optional[TradeProposal]:
    """
    Expert pipeline → LLM synthesis.
    data_gatherer builds the MarketBrief (HFT signals + TimesFM + orderbook).
    A single LLM call synthesizes the brief into a JSON decision.
    No tool access during LLM reasoning — all data is pre-computed.
    """
    from agent.synthesis import run_synthesis, run_ensemble_check, run_devils_advocate, _log_decision

    # Weekend guard: US stock perps have no price discovery on Sat/Sun.
    if _is_stock_perp(inst_id):
        weekday = datetime.now(timezone.utc).weekday()  # 5=Sat, 6=Sun
        if weekday >= 5:
            logger.debug(f"[{inst_id}] Weekend guard: stock perp — skipping new entries.")
            return None

    # Regime scoping: BTC-based regime only applies to crypto instruments.
    effective_regime = regime
    if regime and _is_non_crypto(inst_id):
        from analysis.regime import MarketRegime
        if regime.regime != MarketRegime.EXTREME_FEAR:
            effective_regime = None

    asset_class = get_asset_class(inst_id)
    logger.info(f"[dim][{inst_id}] fetching brief...[/dim]")
    result = await data_gatherer.gather(inst_id, constellation, config)

    past_analyses = memory_vector.query_similar_analyses(inst_id, result.brief[:400], n=3)
    past_context  = memory_vector.format_past_analyses_for_prompt(past_analyses)
    lessons       = memory.get_lessons(ticker=inst_id, n=3)
    lessons_text  = "\n".join(f"  - {l}" for l in lessons) if lessons else ""

    proposal = await run_synthesis(
        inst_id, result.brief, portfolio, effective_regime, past_context, lessons_text,
        config, constellation, system_prompt, memory,
        asset_class=asset_class,
    )
    if proposal is None:
        return None

    # Override both LLM-reported counts with deterministic values.
    proposal.timeframes_aligned = result.tf_alignment
    proposal.signals_aligned = _count_bullish_signals(result.tf_signals, result.dominant_direction)

    signal_strength = compute_signal_strength(
        result.tf_signals, result.dominant_direction,
        timesfm_1h=result.timesfm_1h, timesfm_4h=result.timesfm_4h,
    )
    proposal.confidence = signal_strength
    logger.debug(f"[{inst_id}] computed signal_strength={signal_strength:.3f}")

    # Hard signal strength floor
    if proposal.action == "BUY" and signal_strength < config.risk.min_confidence:
        logger.info(
            f"[{inst_id}] BUY→HOLD | signal_strength={signal_strength:.2f}"
            f" < min={config.risk.min_confidence:.2f}"
        )
        proposal.action = "HOLD"
        return proposal

    # 4H Trend Gate
    sig_4h = next((s for s in result.tf_signals if s.timeframe == "4H"), None)
    if proposal.action == "BUY" and sig_4h is not None:
        if sig_4h.direction == "bearish":
            logger.info(
                f"[{inst_id}] BUY→HOLD | 4H bearish (strength={sig_4h.strength:.2f})"
                f" — no longs against higher-TF trend"
            )
            proposal.action = "HOLD"
            return proposal

    # TimesFM Dual-Bearish Gate
    if proposal.action == "BUY":
        tf1h_dir = result.timesfm_1h.get("direction", "neutral")
        tf4h_dir = result.timesfm_4h.get("direction", "neutral")
        if tf1h_dir == "bearish" and tf4h_dir == "bearish":
            logger.info(
                f"[{inst_id}] BUY→HOLD | TimesFM dual-bearish"
                f" (1H: {result.timesfm_1h.get('next_1step_pct', 0):+.2f}%"
                f" | 4H: {result.timesfm_4h.get('next_1step_pct', 0):+.2f}%)"
            )
            proposal.action = "HOLD"
            return proposal

    # Signal Persistence Gate
    if proposal.action == "BUY":
        if result.direction_streak == 1:
            logger.info(
                f"[{inst_id}] BUY→HOLD | signal fresh (streak=1, need ≥2 confirmed cycles)"
            )
            proposal.action = "HOLD"
            return proposal
        elif result.direction_streak == 0:
            logger.debug(f"[{inst_id}] direction_streak=0 — first data or mixed")
    elif proposal.action in ("SELL", "SELL_ALL"):
        if result.direction_streak >= 2:
            logger.info(
                f"[{inst_id}] {proposal.action}→HOLD | signals still bullish"
                f" (streak={result.direction_streak}) — let OCO run"
            )
            proposal.action = "HOLD"
            return proposal

    # Guard: no candle data → can't compute ATR stops
    if proposal.action == "BUY" and result.atr_pct_avg <= 0:
        logger.info(f"[{inst_id}] BUY→HOLD | atr=0 (insufficient candle data)")
        proposal.action = "HOLD"
        return proposal

    # Kelly-informed, volatility-adjusted TP/SL
    if proposal.action == "BUY" and result.atr_pct_avg > 0:
        k_edge = risk.kelly_edge()
        proposal.stop_loss_pct, proposal.take_profit_pct = _atr_stops(
            result.atr_pct_avg, signal_strength, k_edge
        )

        # TimesFM CI-floor: widen stop if forecast worst-case exceeds ATR stop
        ci_low = result.timesfm_1h.get("ci_p10_pct")
        if ci_low is not None and ci_low < 0:
            ci_sl = abs(ci_low) * 1.05
            if ci_sl > proposal.stop_loss_pct:
                logger.debug(
                    f"[{inst_id}] SL widened by TimesFM CI: {proposal.stop_loss_pct:.2f}%"
                    f" → {ci_sl:.2f}% (ci_p10={ci_low:+.2f}%)"
                )
                proposal.stop_loss_pct = ci_sl

        # Expected Value Thresholding
        ev_ok, ev_dec = ev_check(
            signal_strength,
            proposal.stop_loss_pct,
            proposal.take_profit_pct,
            lookback_days=config.risk.ev_lookback_days,
            min_ev=config.risk.min_ev_threshold,
        )
        if not ev_ok:
            logger.info(
                f"[{inst_id}] EV reject | EV={ev_dec * 100:+.2f}% "
                f"(need >{config.risk.min_ev_threshold * 100:.1f}%  "
                f"SL={proposal.stop_loss_pct:.1f}%  TP={proposal.take_profit_pct:.1f}%  "
                f"sig={signal_strength:.2f})"
            )
            proposal.action = "HOLD"
            return proposal

    # Calibrate confidence toward observed win rate
    proposal.confidence = calibrator.apply(proposal.confidence)

    # Devil's Advocate for uncertain BUY proposals
    da_min = config.llm.da_confidence_min
    da_max = config.llm.da_confidence_max
    if proposal.action == "BUY" and da_min <= proposal.confidence <= da_max:
        proposal = await run_devils_advocate(inst_id, result.brief, proposal, config)

    proposal = await run_ensemble_check(inst_id, proposal, config)
    _log_decision(inst_id, proposal)
    return proposal


# ---------------------------------------------------------------------------
# Single-instrument cycle processing
# ---------------------------------------------------------------------------

async def process_instrument(
    agent,
    i: int,
    inst_id: str,
    total: int,
    portfolio: dict,
    portfolio_value: float,
    open_positions: int,
    returns_data: dict,
    regime_size_mult: float,
    vol_kelly_mult: float,
    allow_new_longs: bool,
    regime_threshold,
    regime,
) -> Optional[tuple]:
    """
    Process a single instrument within run_analysis_cycle.

    Acquires lock, runs analyze_ticker, applies all guards (sell, hold-time,
    profit-lock, regime, re-entry cooldown, correlation, risk check), executes
    trade if approved, then releases lock.

    Returns (portfolio, portfolio_value, open_positions) if a trade was executed
    and the portfolio was refreshed; None otherwise.
    """
    write_agent_state(
        "analyzing",
        ticker=inst_id,
        progress=f"{i+1}/{total}",
        cycle=getattr(agent, "_cycle_count", 0),
    )
    ticker_short = inst_id.replace("-USDT-SWAP", "")
    logger.info(
        f"[cyan][{i+1}/{total}][/cyan] {ticker_short}",
        extra={"markup": True},
    )
    try:
        proposal = await agent._analyze_ticker(inst_id, portfolio, regime)

        if proposal is None or proposal.action == "HOLD":
            logger.info(f"[{inst_id}] HOLD")
            return None

        # Guard: never execute an exit on an instrument we don't hold
        if proposal.action in ("SELL", "SELL_ALL"):
            held = set(portfolio.get("positions", {}).keys())
            if inst_id not in held:
                logger.info(f"[{inst_id}] {proposal.action} skip | no position held")
                return None
            # Normalise: SELL with zero/missing notional → SELL_ALL
            if proposal.action == "SELL" and not (proposal.notional and proposal.notional >= 1.0):
                logger.info(f"[{inst_id}] SELL → SELL_ALL | notional={proposal.notional}")
                proposal.action = "SELL_ALL"
            # Minimum hold time guard
            min_hold_mins = getattr(agent.config.trading, "min_hold_minutes", 60)
            meta = agent._position_meta.get(inst_id)
            if meta and min_hold_mins > 0:
                held_secs = datetime.now(timezone.utc).timestamp() - meta.get("opened_at", 0)
                if held_secs < min_hold_mins * 60:
                    pos_data_exit = portfolio.get("positions", {}).get(inst_id, {})
                    pos_pnl_exit = float(pos_data_exit.get("unrealized_pnl_pct", 0) or 0)
                    if pos_pnl_exit <= -2.5:
                        logger.info(
                            f"[{inst_id}] min_hold bypassed | emergency exit"
                            f" | P&L={pos_pnl_exit:+.2f}% | held {held_secs/60:.0f}m"
                        )
                    else:
                        logger.info(
                            f"[{inst_id}] {proposal.action} skip | held {held_secs/60:.0f}m"
                            f" < min {min_hold_mins}m | P&L={pos_pnl_exit:+.2f}%"
                        )
                        return None

            # Profit-lock guard: only block early exits of profitable positions
            pos_data = portfolio.get("positions", {}).get(inst_id, {})
            pos_pnl = float(pos_data.get("unrealized_pnl_pct", 0) or 0)
            if 1.0 < pos_pnl < 6.0:
                logger.info(
                    f"[{inst_id}] {proposal.action} → HOLD | P&L={pos_pnl:+.2f}% in profit zone"
                    f" — letting TP order run"
                )
                return None

        if proposal.action == "BUY" and not allow_new_longs:
            logger.warning(f"[{inst_id}] BUY blocked | regime=no_longs")
            return None

        # Re-entry cooldown
        if proposal.action == "BUY":
            last_sell_ts = agent._last_sold.get(inst_id, 0)
            if last_sell_ts > 0:
                cooldown_secs = getattr(agent.config.trading, "min_hold_minutes", 60) * 60
                secs_since_sell = datetime.now(timezone.utc).timestamp() - last_sell_ts
                if secs_since_sell < cooldown_secs:
                    logger.info(
                        f"[{inst_id}] BUY skip | re-entry cooldown"
                        f" ({secs_since_sell/60:.0f}m since last sell, need {cooldown_secs/60:.0f}m)"
                    )
                    return None

        # Guard: don't add to an existing position
        if proposal.action == "BUY" and inst_id in portfolio.get("positions", {}):
            logger.info(f"[{inst_id}] BUY skip | already held")
            return None

        # Correlation guard
        if proposal.action == "BUY":
            current_instruments = list(portfolio.get("positions", {}).keys())
            corr_safe, corr_msg = check_correlation(
                inst_id, current_instruments,
                threshold=agent.config.risk.correlation_threshold,
                returns_data=returns_data,
            )
            if not corr_safe:
                logger.warning(f"[{inst_id}] BUY blocked | correlation | {corr_msg}")
                return None

        price_side = "buy" if proposal.action == "BUY" else "sell"
        current_price = await agent._get_current_price(inst_id, price_side)

        # Recompute notional from Kelly for BUY
        if proposal.action == "BUY":
            kelly = agent.risk.kelly_notional(
                confidence=proposal.confidence,
                portfolio_value=portfolio_value,
                regime_size_multiplier=regime_size_mult,
                vol_mult=vol_kelly_mult,
            )
            min_notional = agent.config.trading.min_order_notional
            max_notional = portfolio_value * agent.config.risk.max_position_size_pct / 100

            available_cash = portfolio.get("cash", 0.0)
            if kelly > available_cash:
                kelly = available_cash * 0.95
                logger.info(
                    f"[{inst_id}] notional clamped | ${kelly:.2f} | free=${available_cash:.2f}"
                )

            if kelly < min_notional:
                if min_notional <= max_notional and min_notional <= available_cash:
                    kelly = min_notional
                else:
                    logger.warning(
                        f"[{inst_id}] BUY skip | kelly=${kelly:.2f} < min=${min_notional:.2f}"
                        f" | cash=${available_cash:.2f}"
                    )
                    return None
            proposal.notional = kelly

            if getattr(proposal, "size_reduction_factor", 1.0) < 1.0:
                reduced = round(proposal.notional * proposal.size_reduction_factor, 2)
                logger.info(f"[{inst_id}] DA reduce applied | ${proposal.notional:.2f} → ${reduced:.2f}")
                proposal.notional = reduced

        # Non-crypto instruments use base min_confidence, not BTC regime threshold
        effective_threshold = (
            agent.config.risk.min_confidence
            if _is_non_crypto(inst_id)
            else regime_threshold
        )
        approved, rejection = agent.risk.check(
            proposal, portfolio_value, open_positions,
            current_price, effective_threshold,
            available_cash=portfolio.get("cash"),
        )

        if not approved:
            logger.warning(
                f"[{inst_id}] REJECTED | {proposal.action} | rule={rejection.rule} | {rejection.detail}"
            )
            return None

        write_agent_state(
            "executing",
            ticker=inst_id,
            action=proposal.action,
            confidence=round(proposal.confidence, 2),
        )
        trade_id = await agent._execute_trade(proposal, current_price, portfolio)

        if trade_id != -1:
            memory_vector.store_analysis(
                ticker=inst_id,
                reasoning=proposal.reasoning,
                action=proposal.action,
                confidence=proposal.confidence,
                trade_id=trade_id,
            )
            portfolio = await agent._refresh_portfolio()
            portfolio_value = portfolio.get("value", 0.0)
            open_positions = len(portfolio.get("positions", {}))
            return portfolio, portfolio_value, open_positions

    except Exception as e:
        logger.error(f"[{inst_id}] Analysis failed: {e}", exc_info=True)
    finally:
        agent.risk.release_ticker_lock(inst_id)

    return None
