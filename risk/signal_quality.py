"""
Signal Quality Monitor — IC (Information Coefficient) computation and alpha decay detection.

IC = Spearman rank correlation between signal direction and subsequent trade P&L.
  > 0.05 = signal has edge
  0.03–0.05 = borderline
  ≤ 0.03 = decaying or noise
  negative = signal may be inverting (sell what it says to buy)

Called from the daily review job only (not every cycle) — results are cached 24h.
"""

import logging
from datetime import datetime
from typing import Optional

import db

logger = logging.getLogger("cynosure.signal_quality")

_SIGNAL_TYPES = ["rsi_1h", "ema_1h", "ofi_1h", "direction_4h", "timesfm_4h"]
_CACHE_TTL = 86400  # 24h


def _spearman_ic(pairs: list[tuple[float, float]]) -> Optional[float]:
    """Compute Spearman rank correlation between signal scores and trade P&L."""
    n = len(pairs)
    if n < 10:
        return None

    def _rank(values: list[float]) -> list[float]:
        indexed = sorted(enumerate(values), key=lambda x: x[1])
        ranks = [0.0] * n
        for rank_val, (orig_idx, _) in enumerate(indexed, 1):
            ranks[orig_idx] = float(rank_val)
        return ranks

    signals = [p[0] for p in pairs]
    outcomes = [p[1] for p in pairs]

    r_sig = _rank(signals)
    r_out = _rank(outcomes)

    d_sq = sum((r_sig[i] - r_out[i]) ** 2 for i in range(n))
    ic = 1.0 - (6.0 * d_sq) / (n * (n * n - 1))
    return round(ic, 4)


class SignalQualityMonitor:
    """Computes Spearman IC per signal type and detects alpha decay."""

    def __init__(self, decay_threshold: float = 0.03, min_samples: int = 10):
        self.decay_threshold = decay_threshold
        self.min_samples = min_samples
        # cache: signal_type → (unix_timestamp, Optional[float])
        self._cache: dict[str, tuple[float, Optional[float]]] = {}

    def compute_ic(self, signal_type: str, days: int = 14) -> Optional[float]:
        """
        Compute Spearman IC for a signal type over the last N days.
        Result is cached for 24h.
        """
        now = datetime.now().timestamp()
        cached = self._cache.get(signal_type)
        if cached and (now - cached[0]) < _CACHE_TTL:
            return cached[1]

        try:
            pairs = db.get_signal_outcome_pairs(signal_type, days=days)
            ic = _spearman_ic(pairs)
            self._cache[signal_type] = (now, ic)
            logger.info(
                f"IC({signal_type}, {days}d): {ic:.4f} (n={len(pairs)})"
                if ic is not None
                else f"IC({signal_type}, {days}d): N/A (only {len(pairs)} samples)"
            )
            return ic
        except Exception as e:
            logger.warning(f"IC computation failed for '{signal_type}': {e}")
            return None

    def invalidate_cache(self):
        """Force cache refresh on the next call. Call after outcome sync."""
        self._cache.clear()

    def check_all_for_decay(self, days: int = 14) -> dict[str, Optional[float]]:
        """
        Check all tracked signal types for alpha decay.
        Logs a warning for each signal with IC ≤ decay_threshold.
        Returns dict of signal_type → IC value (None = insufficient data).
        """
        results: dict[str, Optional[float]] = {}
        for sig_type in _SIGNAL_TYPES:
            ic = self.compute_ic(sig_type, days=days)
            results[sig_type] = ic
            if ic is None:
                continue
            if ic <= self.decay_threshold:
                logger.warning(
                    f"[ALPHA DECAY] '{sig_type}' IC={ic:.4f} ≤ threshold {self.decay_threshold:.3f} — "
                    f"signal may have lost its edge."
                )
            else:
                logger.info(f"Signal '{sig_type}' OK: IC={ic:.4f}")
        return results

    async def notify_decay(
        self, results: dict[str, Optional[float]], notify_fn
    ) -> None:
        """Send a Telegram alert listing all decaying signals."""
        decaying = [
            f"{sig}: IC={ic:.4f}"
            for sig, ic in results.items()
            if ic is not None and ic <= self.decay_threshold
        ]
        if not decaying:
            return
        try:
            await notify_fn(
                "[ALPHA DECAY DETECTED]\n"
                f"Signals below IC threshold ({self.decay_threshold}):\n"
                + "\n".join(f"  • {d}" for d in decaying)
            )
        except Exception as e:
            logger.debug(f"Alpha decay notify failed: {e}")


# Module-level singleton
_monitor = SignalQualityMonitor()


def get_monitor() -> SignalQualityMonitor:
    return _monitor
