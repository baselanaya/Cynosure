"""
TimesFM 2.5 (200M) — zero-shot time-series price forecasting.

Runs locally via the HuggingFace Transformers port of Google's TimesFM.
Provides directional forecasts and confidence intervals from raw close prices.

Model loads lazily on first call and stays in memory.
Fails gracefully if transformers/torch not installed.

Install:
    pip install transformers torch
    (model auto-downloads ~800MB from HuggingFace on first use)

VRAM note: Model runs on CPU by default to avoid competing with Qwen (~5.5GB).
Set TIMESFM_DEVICE=cuda to use GPU if you have >7GB VRAM free.
"""

import asyncio
import logging
import os

logger = logging.getLogger("cynosure.forecaster")

_AVAILABLE = False
_model = None
_device: str = "cpu"

_PATCH_LEN = 32   # TimesFM 2.5 200M patches input in windows of 32; input must be a multiple

try:
    import torch
    from transformers import TimesFm2_5ModelForPrediction  # transformers ≥ 4.48 / 5.x
    _AVAILABLE = True
except ImportError:
    logger.info("transformers/torch not installed — TimesFM disabled. Run: pip install transformers torch")


def _get_device() -> str:
    requested = os.getenv("TIMESFM_DEVICE", "cuda").lower()  # default: GPU
    if requested == "cuda":
        import torch as _t
        return "cuda" if _t.cuda.is_available() else "cpu"
    return "cpu"


def _load_model():
    global _model, _device
    if _model is not None:
        return _model
    if not _AVAILABLE:
        return None
    try:
        _device = _get_device()
        logger.info(f"Loading TimesFM 2.5 200M on {_device} (first-time download ~800MB)...")
        m = TimesFm2_5ModelForPrediction.from_pretrained("google/timesfm-2.5-200m-transformers")
        m = m.to(torch.float32)
        m.train(False)   # PyTorch inference mode (equivalent to model.eval())
        _model = m.to(_device)
        logger.info(f"TimesFM loaded on {_device}.")
        return _model
    except Exception as e:
        logger.warning(f"TimesFM failed to load: {e}")
        return None


def _forecast_sync(closes: list[float], horizon: int = 4) -> dict:
    """
    Synchronous inference. Takes close prices (oldest first) and returns a
    forecast dict with directional signal and confidence interval.

    horizon: how many future steps to forecast (in the same bar unit as input —
             pass 1H closes → horizon=4 means 4 hours ahead).
    """
    # TimesFM 2.5 patches input in windows of _PATCH_LEN; input must be an exact multiple.
    # Truncate to the largest multiple of _PATCH_LEN that fits within closes (max 512).
    max_ctx = (min(len(closes), 512) // _PATCH_LEN) * _PATCH_LEN
    if not _AVAILABLE or max_ctx < _PATCH_LEN:
        return {}

    model = _load_model()
    if model is None:
        return {}

    try:
        # Use exactly max_ctx points — the most recent ones (oldest entries dropped)
        ctx_closes = closes[-max_ctx:]
        tensor = torch.tensor(ctx_closes, dtype=torch.float32).to(_device)
        ctx_len = max_ctx

        with torch.no_grad():
            outputs = model(past_values=[tensor], forecast_context_len=ctx_len)

        # mean_predictions: shape [batch, prediction_horizon] in price space
        mean = outputs.mean_predictions[0].cpu().tolist()

        last_price = closes[-1]
        if last_price <= 0:
            return {}

        horizon = min(horizon, len(mean))
        pct_changes = [(p - last_price) / last_price * 100 for p in mean[:horizon]]

        next_step_pct = round(pct_changes[0], 3)
        end_pct = round(pct_changes[-1], 3)
        direction = "bullish" if end_pct > 0.30 else "bearish" if end_pct < -0.30 else "neutral"

        result: dict = {
            "direction": direction,
            "next_1step_pct": next_step_pct,
            f"next_{horizon}step_pct": end_pct,
        }

        # Confidence interval from quantile outputs (p10 / p90)
        if hasattr(outputs, "full_predictions") and outputs.full_predictions is not None:
            full = outputs.full_predictions[0].cpu().tolist()  # [steps, quantiles]
            if len(full) >= horizon and len(full[0]) >= 2:
                q_low = full[horizon - 1][0]
                q_high = full[horizon - 1][-1]
                result["ci_p10_pct"] = round((q_low - last_price) / last_price * 100, 3)
                result["ci_p90_pct"] = round((q_high - last_price) / last_price * 100, 3)

        return result

    except Exception as e:
        logger.warning(f"TimesFM inference error: {e}")
        return {}


async def forecast(closes: list[float], horizon: int = 4) -> dict:
    """Async wrapper — runs blocking inference in a thread pool."""
    if not closes or len(closes) < _PATCH_LEN:
        return {}
    return await asyncio.to_thread(_forecast_sync, closes, horizon)


def format_for_prompt(forecast_dict: dict, bar: str = "1H") -> str:
    """Compact one-line string for injecting into LLM context."""
    if not forecast_dict:
        return "unavailable"
    d = forecast_dict.get("direction", "?")
    n1 = forecast_dict.get("next_1step_pct", 0)
    horizon_key = next(
        (k for k in forecast_dict if k.startswith("next_") and "step" in k and k != "next_1step_pct"),
        None,
    )
    end_pct = forecast_dict.get(horizon_key, n1) if horizon_key else n1
    ci_low = forecast_dict.get("ci_p10_pct")
    ci_high = forecast_dict.get("ci_p90_pct")

    parts = [f"direction={d}", f"next_{bar}={n1:+.2f}%", f"horizon={end_pct:+.2f}%"]
    if ci_low is not None and ci_high is not None:
        parts.append(f"80%CI=[{ci_low:+.2f}%,{ci_high:+.2f}%]")
    return ", ".join(parts)
