"""
Confidence Calibration — adjusts LLM-reported confidence toward observed win rates.

Bins closed trades by confidence bucket (0.0–0.1, 0.1–0.2, …, 0.9–1.0) and computes
the actual win rate per bucket. Scales reported confidence toward observed accuracy.

Constraints:
  - Max 25% downward correction per call (avoids overcorrection)
  - Requires ≥ 30 closed trades per bucket before activating (avoids spurious small samples)
  - Blend: 70% LLM confidence + 30% observed win rate (conservative)
"""

import logging
from typing import Optional

import db

logger = logging.getLogger("cynosure.calibration")

_MIN_TRADES = 30
_MAX_REDUCTION = 0.25
_LLM_WEIGHT = 0.7
_OBS_WEIGHT = 0.3


class ConfidenceCalibrator:
    """Calibrates LLM confidence toward empirically observed win rates."""

    def __init__(
        self,
        min_trades: int = _MIN_TRADES,
        max_reduction: float = _MAX_REDUCTION,
    ):
        self.min_trades = min_trades
        self.max_reduction = max_reduction
        self._curve: Optional[dict] = None

    def _get_curve(self) -> dict:
        """Lazy-load and cache calibration curve from DB."""
        if self._curve is None:
            self._curve = db.get_calibration_curve()
        return self._curve

    def invalidate(self):
        """Force curve refresh after daily review."""
        self._curve = None

    def apply(self, confidence: float) -> float:
        """
        Adjust confidence toward observed accuracy for its bucket.
        Returns confidence unchanged when insufficient trade history exists.
        """
        curve = self._get_curve()
        if not curve:
            return confidence

        # Bucket key: floor to one decimal (e.g. 0.72 → "0.7", 0.80 → "0.8")
        bucket_key = f"{int(confidence * 10) / 10:.1f}"
        bucket = curve.get(bucket_key)

        if bucket is None or bucket.get("trades", 0) < self.min_trades:
            return confidence

        observed_wr = bucket["win_rate"]

        # Blend LLM confidence with observed win rate
        calibrated = confidence * _LLM_WEIGHT + observed_wr * _OBS_WEIGHT

        # Cap downward correction
        reduction = confidence - calibrated
        if reduction > self.max_reduction:
            calibrated = confidence - self.max_reduction

        calibrated = round(max(0.0, min(1.0, calibrated)), 3)

        if abs(confidence - calibrated) > 0.005:
            logger.debug(
                f"Calibration: {confidence:.3f} → {calibrated:.3f} "
                f"(bucket={bucket_key}, observed WR={observed_wr:.0%}, n={bucket['trades']})"
            )

        return calibrated

    def get_curve_summary(self) -> dict:
        """Return the calibration curve for dashboard display."""
        return self._get_curve()


# Module-level singleton
_calibrator = ConfidenceCalibrator()


def get_calibrator() -> ConfidenceCalibrator:
    return _calibrator
