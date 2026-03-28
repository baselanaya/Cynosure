"""
Risk Governance Engine

Pre-trade checks + Kelly Criterion position sizing +
market-level circuit breaker + paper-to-live transition gate.

Crypto-adapted: no PDT rule, no sector limits, wider volatility bands.
"""

import logging
from dataclasses import dataclass
from datetime import date
from typing import Optional

import db
from config import RiskConfig

logger = logging.getLogger("cynosure.risk")


@dataclass
class TradeProposal:
    ticker: str
    action: str                  # BUY | SELL | SELL_ALL | HOLD
    order_type: str              # market | limit
    confidence: float            # 0.0–1.0, LLM-reported
    reasoning: str
    signals_aligned: int
    timeframes_aligned: int = 0
    notional: Optional[float] = None   # USDT amount (e.g. 50.0 → buy $50 worth)
    quantity: Optional[float] = None   # fallback: contract count
    stop_loss_pct: float = 3.0
    take_profit_pct: float = 8.0
    limit_price: Optional[float] = None
    size_reduction_factor: float = 1.0  # DA REDUCE_SIZE sets this to 0.6; applied to Kelly in caller


@dataclass
class RejectionReason:
    rule: str
    detail: str


class RiskEngine:
    """Stateful risk engine. Must be updated after every trade and daily P&L change."""

    def __init__(self, config: RiskConfig):
        self.cfg = config   # mutable — safe to reassign via hot-reload (state not reset)
        self._reset_daily()
        # Per-ticker analysis lock to prevent concurrent double-execution
        self._analysis_in_progress: set[str] = set()
        # Grace period after manual resume — skips consecutive-loss CB for N cycles
        self._cb_grace_cycles: int = 0
        # Seed daily P&L from today's DB record so the loss limit survives restarts
        self._seed_pnl_from_db()

    def _seed_pnl_from_db(self):
        """Load today's P&L and trade count from DB so limits survive restarts."""
        try:
            today_str = str(date.today())
            latest = db.get_latest_performance()
            if latest.get("date") == today_str and latest.get("daily_pnl_pct") is not None:
                self.daily_pnl_pct = float(latest["daily_pnl_pct"])
                logger.info(f"Seeded daily P&L from DB: {self.daily_pnl_pct:.2f}%")
            # Seed trade count — only BUY entries count toward the daily cap
            today_trades = db.get_today_trades()
            buy_count = sum(1 for t in today_trades if t.get("action") == "BUY")
            if buy_count > 0:
                self.daily_trades = buy_count
                logger.info(f"Seeded daily trades from DB: {self.daily_trades}")
        except Exception as e:
            logger.warning(f"Could not seed daily state from DB: {e}")

    def _reset_daily(self):
        self._date = date.today()
        self.daily_trades: int = 0
        self.daily_pnl_pct: float = 0.0
        self.trading_halted: bool = False
        self.halt_reason: str = ""
        self._halt_is_daily: bool = False  # True = daily-loss halt (clears on rollover)

    def _check_date_rollover(self):
        if date.today() != self._date:
            logger.info("New trading day — resetting daily risk counters.")
            # Preserve persistent halts (consecutive-loss CB) across midnight rollover;
            # only daily-loss halts are tied to the calendar day and can be cleared.
            was_halted = self.trading_halted
            halt_reason = self.halt_reason
            halt_is_daily = getattr(self, "_halt_is_daily", False)
            self._reset_daily()
            if was_halted and not halt_is_daily:
                self.trading_halted = True
                self.halt_reason = halt_reason
                logger.warning(f"Persistent halt carried over to new day: {halt_reason}")

    def acquire_ticker_lock(self, ticker: str) -> bool:
        """Try to acquire an analysis lock for a ticker. Returns False if already running."""
        if ticker in self._analysis_in_progress:
            return False
        self._analysis_in_progress.add(ticker)
        return True

    def release_ticker_lock(self, ticker: str):
        self._analysis_in_progress.discard(ticker)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def check(
        self,
        proposal: TradeProposal,
        portfolio_value: float,
        open_positions: int,
        current_price: float,
        regime_confidence_threshold: Optional[float] = None,
        available_cash: Optional[float] = None,
    ) -> tuple[bool, Optional[RejectionReason]]:
        """
        Run all pre-trade checks. Returns (approved, rejection_reason).
        Call this before every order submission.
        """
        self._check_date_rollover()

        if proposal.action in ("HOLD",):
            return True, None

        # 1. Trading halted — blocks new entries; exits (SELL/SELL_ALL) always allowed
        if self.trading_halted and proposal.action == "BUY":
            return False, RejectionReason(
                "trading_halted",
                f"Trading halted: {self.halt_reason}",
            )

        # 2. Daily trade circuit breaker — applies to BUY entries only
        if proposal.action == "BUY" and self.daily_trades >= self.cfg.max_daily_trades:
            return False, RejectionReason(
                "max_daily_trades",
                f"Daily trade limit of {self.cfg.max_daily_trades} reached.",
            )

        # Checks 3–8 below are entry-quality gates — only apply to BUY orders.
        # SELL / SELL_ALL are exits: never block them on confidence or signal count.
        if proposal.action in ("SELL", "SELL_ALL"):
            return True, None

        # 3. Minimum signal strength (confidence) gate
        # Regime threshold can only RAISE the bar, never lower it below min_confidence.
        threshold = max(regime_confidence_threshold or 0.0, self.cfg.min_confidence)
        if proposal.confidence < threshold:
            return False, RejectionReason(
                "min_confidence",
                f"Signal strength {proposal.confidence:.2f} below threshold {threshold:.2f}.",
            )

        # 4. Minimum independent signals
        if proposal.signals_aligned < self.cfg.min_signals_aligned:
            return False, RejectionReason(
                "min_signals_aligned",
                f"Only {proposal.signals_aligned} signals aligned; need {self.cfg.min_signals_aligned}.",
            )

        # 4b. Minimum timeframes aligned (at least 2 of 3 required for BUY)
        if proposal.timeframes_aligned > 0 and proposal.timeframes_aligned < 2:
            return False, RejectionReason(
                "min_timeframes_aligned",
                f"Only {proposal.timeframes_aligned}/3 timeframe(s) agree; need at least 2.",
            )

        # 5. Max open positions (BUY only)
        if open_positions >= self.cfg.max_open_positions:
            return False, RejectionReason(
                "max_open_positions",
                f"Already at max {self.cfg.max_open_positions} open positions.",
            )

        # 6. Position size + cash availability
        if portfolio_value > 0:
            trade_value = (
                proposal.notional
                if proposal.notional is not None
                else (proposal.quantity or 0) * current_price
            )
            if trade_value > 0:
                pct = (trade_value / portfolio_value) * 100
                max_notional = portfolio_value * self.cfg.max_position_size_pct / 100
                if pct > self.cfg.max_position_size_pct:
                    return False, RejectionReason(
                        "max_position_size",
                        f"Trade ${trade_value:.2f} is {pct:.1f}% of portfolio; "
                        f"max is {self.cfg.max_position_size_pct}% (${max_notional:.2f}).",
                    )

                # Cash availability: reject if order exceeds free margin
                if available_cash is not None and trade_value > available_cash:
                    return False, RejectionReason(
                        "insufficient_cash",
                        f"Order ${trade_value:.2f} exceeds available cash ${available_cash:.2f}.",
                    )

            if proposal.notional is not None and proposal.notional < 3.0:
                return False, RejectionReason(
                    "min_notional",
                    f"Notional ${proposal.notional:.2f} below $3.00 minimum (OKX floor).",
                )

        # 7. Daily loss circuit breaker (redundant with update_daily_pnl but checked here too)
        if self.daily_pnl_pct <= -self.cfg.daily_loss_limit_pct:
            return False, RejectionReason(
                "daily_loss_limit",
                f"Daily loss of {self.daily_pnl_pct:.2f}% exceeds limit of {self.cfg.daily_loss_limit_pct}%.",
            )

        # 8. Max cumulative loss per ticker over 14-day window (BUY only)
        if proposal.action == "BUY":
            ticker_stats = db.get_ticker_stats(proposal.ticker, days=14)
            if ticker_stats.get("cumulative_pnl_pct", 0) < -self.cfg.max_ticker_loss_pct:
                return False, RejectionReason(
                    "max_ticker_loss",
                    f"{proposal.ticker} cumulative P&L {ticker_stats['cumulative_pnl_pct']:.1f}% "
                    f"over 14d exceeds -{self.cfg.max_ticker_loss_pct}% limit.",
                )

        return True, None

    # ------------------------------------------------------------------
    # Kelly Criterion position sizing
    # ------------------------------------------------------------------

    def kelly_notional(
        self,
        confidence: float,
        portfolio_value: float,
        regime_size_multiplier: float = 1.0,
        vol_mult: float = 1.0,
    ) -> float:
        """
        Compute optimal notional using Fractional Kelly Criterion.

        Full Kelly: f* = (b*p - q) / b
          where b = avg_win / avg_loss, p = win_rate, q = 1 - win_rate

        Uses half-Kelly for safety. Falls back to conservative default
        when less than 10 closed trades exist in history.
        """
        # Hard ceiling is always config max — regime multiplier only scales the Kelly fraction.
        max_notional = portfolio_value * self.cfg.max_position_size_pct / 100

        stats = db.get_performance_stats(days=60)
        closed = stats.get("closed_trades", 0)

        if closed < 10:
            # Not enough history — use half of max, scaled lightly by confidence (50–100%)
            conf_scale = 0.5 + confidence * 0.5
            notional = max_notional * 0.5 * conf_scale
        else:
            win_rate = stats.get("win_rate", 0.5)
            avg_win = stats.get("avg_win_pct", 8.0)   # default: 8% target
            avg_loss = stats.get("avg_loss_pct", 3.0)  # default: 3% stop

            b = avg_win / avg_loss if avg_loss > 0 else 2.67
            p = win_rate
            q = 1.0 - p

            kelly_f = (b * p - q) / b
            kelly_f = max(0.02, min(kelly_f, 0.25))   # clamp to 2–25%
            half_kelly = kelly_f * 0.5
            # Confidence scales position between 50% and 100% of half-Kelly.
            # Avoids double-penalizing already-conservative half-Kelly with a
            # 0–1 linear multiplier that would shrink strong signals to ~8% of full Kelly.
            conf_scale = 0.5 + confidence * 0.5   # maps [0, 1] → [0.50, 1.00]
            notional = portfolio_value * half_kelly * conf_scale * regime_size_multiplier * vol_mult

        return round(max(1.0, min(notional, max_notional)), 2)

    # ------------------------------------------------------------------
    # Kelly edge (for TP/SL scaling)
    # ------------------------------------------------------------------

    def kelly_edge(self, lookback_days: int = 60) -> float:
        """
        Expose the raw Kelly edge f* for TP/SL asymmetry scaling.
        Returns 0.0–0.25 (clamped). Higher edge → more aggressive TP target.
        Falls back to 0.05 when insufficient history.
        """
        stats = db.get_performance_stats(days=lookback_days)
        closed = stats.get("closed_trades", 0)

        if closed < 10:
            return 0.05  # conservative default

        win_rate = stats.get("win_rate", 0.5)
        avg_win = stats.get("avg_win_pct", 8.0)
        avg_loss = stats.get("avg_loss_pct", 3.0)

        b = avg_win / avg_loss if avg_loss > 0 else 2.67
        p = win_rate
        q = 1.0 - p

        kelly_f = (b * p - q) / b
        return max(0.0, min(kelly_f, 0.25))

    # ------------------------------------------------------------------
    # State updates
    # ------------------------------------------------------------------

    def record_trade(self):
        self._check_date_rollover()
        self.daily_trades += 1

    def check_consecutive_losses(self) -> bool:
        """
        Query the last N closed trades. If all are losses, halt trading.
        Returns True if the circuit breaker fired.
        Skipped for _cb_grace_cycles after a manual resume to prevent
        immediately re-halting on the same historical losses.
        """
        if getattr(self, "_cb_grace_cycles", 0) > 0:
            self._cb_grace_cycles -= 1
            logger.info(f"CB grace period: skipping consecutive-loss check ({self._cb_grace_cycles} cycles left).")
            return False
        n = self.cfg.max_consecutive_losses
        recent = db.get_recent_outcomes(n)
        if len(recent) >= n and all(o == "loss" for o in recent):
            self._halt(f"{n} consecutive losses — circuit breaker triggered.")
            return True
        return False

    def update_daily_pnl(self, pnl_pct: float):
        self._check_date_rollover()
        self.daily_pnl_pct = pnl_pct
        if pnl_pct <= -self.cfg.daily_loss_limit_pct and not self.trading_halted:
            self._halt(f"Daily loss limit of {self.cfg.daily_loss_limit_pct}% reached (P&L: {pnl_pct:.2f}%).")
            self._halt_is_daily = True  # this halt expires at midnight

    def _halt(self, reason: str):
        self.trading_halted = True
        self.halt_reason = reason
        logger.warning(f"TRADING HALTED: {reason}")

    def halt(self, reason: str = "Manual halt via Telegram"):
        self._halt(reason)

    def resume(self):
        self.trading_halted = False
        self.halt_reason = ""
        # Grant 3 grace cycles so the CB doesn't immediately re-fire on the
        # same historical losses that triggered the original halt.
        self._cb_grace_cycles = 3
        logger.info("Trading resumed (CB grace: 3 cycles).")

    def status(self) -> dict:
        return {
            "date": str(self._date),
            "daily_trades": self.daily_trades,
            "daily_pnl_pct": self.daily_pnl_pct,
            "trading_halted": self.trading_halted,
            "halt_reason": self.halt_reason,
            "max_daily_trades": self.cfg.max_daily_trades,
            "daily_loss_limit_pct": self.cfg.daily_loss_limit_pct,
        }


# ------------------------------------------------------------------
# Paper-to-live transition gate
# ------------------------------------------------------------------

def check_live_readiness() -> tuple[bool, list[str]]:
    """
    Validates whether the system has earned the right to go live.
    Returns (ready, list_of_issues).
    """
    issues = []
    stats = db.get_performance_stats(days=90)

    MIN_DAYS = 20
    MIN_WIN_RATE = 0.52
    MIN_SHARPE = 0.8

    trading_days = stats.get("trading_days", 0)
    win_rate = stats.get("win_rate", 0.0)
    sharpe = stats.get("sharpe_ratio", 0.0)

    if trading_days < MIN_DAYS:
        issues.append(f"Need {MIN_DAYS - trading_days} more trading days (have {trading_days}, need {MIN_DAYS})")

    if win_rate < MIN_WIN_RATE:
        issues.append(f"Win rate {win_rate:.1%} below {MIN_WIN_RATE:.0%} minimum")

    if sharpe < MIN_SHARPE:
        issues.append(f"Sharpe ratio {sharpe:.2f} below {MIN_SHARPE} minimum")

    if stats.get("total_trades", 0) < 30:
        issues.append(f"Need at least 30 trades for statistical validity (have {stats.get('total_trades', 0)})")

    return len(issues) == 0, issues


# ------------------------------------------------------------------
# Deterministic Signal Strength (replaces LLM confidence)
# ------------------------------------------------------------------

# Timeframe importance weights — higher TFs are more reliable
_TF_WEIGHTS = {
    "4H": 0.50,
    "1H": 0.35,
    "15m": 0.15,
}


def compute_signal_strength(
    tf_signals: list,
    dominant_direction: str,
    timesfm_1h: dict = None,
    timesfm_4h: dict = None,
) -> float:
    """
    Deterministic confidence replacement — computed from technical signal alignment
    plus TimesFM forecast agreement.

    Returns 0.0–1.0 based on:
      - Per-TF strength (0.0–1.0 from technical_expert.analyze), weighted by TF importance
      - TimesFM 1H and 4H direction agreement (each contributes up to 15% boost/penalty)

    TimesFM weighting:
      - Both horizons agree with dominant_direction: +0.15 to score
      - Both horizons disagree: -0.15 penalty
      - Mixed or unavailable: no effect
    """
    if not tf_signals or dominant_direction == "neutral":
        return 0.0

    total_weight = 0.0
    weighted_strength = 0.0

    for sig in tf_signals:
        tf = getattr(sig, "timeframe", "")
        direction = getattr(sig, "direction", "neutral")
        strength = getattr(sig, "strength", 0.0)

        weight = _TF_WEIGHTS.get(tf, 0.15)
        total_weight += weight

        if direction == dominant_direction:
            weighted_strength += weight * strength
        elif direction == "neutral":
            pass
        else:
            weighted_strength -= weight * strength * 0.5

    if total_weight <= 0:
        return 0.0

    raw = float(weighted_strength / total_weight)

    # TimesFM adjustment — treat each horizon as an independent vote
    # Weight: 0.15 total split across 1H (0.08) and 4H (0.07) horizons
    for fcast, boost in ((timesfm_1h, 0.08), (timesfm_4h, 0.07)):
        if not fcast:
            continue
        fd = fcast.get("direction", "neutral")
        if fd == dominant_direction:
            raw += boost
        elif fd not in ("neutral", None) and fd != dominant_direction:
            raw -= boost

    return round(float(max(0.0, min(1.0, raw))), 3)


# ------------------------------------------------------------------
# Expected Value Thresholding
# ------------------------------------------------------------------

def ev_check(
    signal_strength: float,
    stop_pct: float,
    tp_pct: float,
    lookback_days: int = 60,
    min_ev: float = 0.005,
) -> tuple[bool, float]:
    """
    Expected Value gate — reject trades where EV ≤ min_ev.

    EV formula (decimal form):
        EV = (win_rate × tp) - ((1 - win_rate) × stop)
        where tp = tp_pct / 100, stop = stop_pct / 100

    min_ev is in decimal form: 0.005 = 0.5% minimum expected return.

    Uses historical win rate from DB (falls back to 0.50 with <10 trades).
    signal_strength modulates win_rate: higher signal quality → higher
    estimated win probability (capped at ±10% adjustment).

    Returns (approved, ev_decimal) where ev_decimal * 100 = EV in %.
    """
    stats = db.get_performance_stats(days=lookback_days)
    closed = stats.get("closed_trades", 0)

    base_wr = 0.40 if closed < 10 else stats.get("win_rate", 0.50)

    # Signal strength adjusts win rate: 0.5 strength = no adjustment
    # 1.0 strength = +10%, 0.0 strength = -10%
    wr_adj = (signal_strength - 0.5) * 0.20
    estimated_wr = max(0.1, min(0.9, base_wr + wr_adj))

    # Divide by 100 so tp/stop are decimal fractions — keeps ev in decimal form
    # (matching min_ev=0.005 = 0.5% threshold)
    tp  = tp_pct  / 100.0
    sl  = stop_pct / 100.0
    ev  = float(estimated_wr * tp - (1.0 - estimated_wr) * sl)

    return ev > min_ev, round(ev, 5)

