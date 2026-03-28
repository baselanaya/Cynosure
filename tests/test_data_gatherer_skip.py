import asyncio
import pytest
from unittest.mock import AsyncMock, patch, call
from analysis.asset_profile import AssetClass

# We test that certain tools are NOT called for non-crypto instruments.
# We mock constellation.call_tool and verify which tool names were called.

@pytest.mark.asyncio
async def test_stock_skips_crypto_signals():
    """AAPL should not fetch funding_rate, OI, news, L/S ratio, or liquidations."""
    call_log = []

    async def fake_call_tool(name, args):
        call_log.append(name)
        # Return minimal valid responses
        if "candles" in name:
            return "[]"
        return "{}"

    class FakeConstellation:
        def __init__(self):
            self.call_tool = fake_call_tool

    class FakeConfig:
        class llm:
            model = "test"

    with patch("analysis.data_gatherer.db") as mock_db, \
         patch("analysis.data_gatherer.forecaster") as mock_fc, \
         patch("analysis.data_gatherer.technical_expert") as mock_te, \
         patch("analysis.data_gatherer.orderbook_expert") as mock_ob, \
         patch("analysis.data_gatherer._fetch_ls_ratio") as mock_ls:
        mock_db.get_signal_trend_summary.return_value = ""
        mock_db.get_direction_streak.return_value = 0
        mock_db.record_signal.return_value = None
        mock_fc.forecast = AsyncMock(return_value={})
        mock_fc.format_for_prompt.return_value = ""
        mock_te.analyze.return_value = type("S", (), {"direction": "neutral", "strength": 0.5,
            "rsi": 50, "ema_alignment": "mixed", "macd_signal": "neutral",
            "volume_ratio": 1.0, "atr_pct": 0.5, "bb_position": "middle",
            "ofi": 0.0, "rv_zscore": 0.0, "jump_detected": False,
            "vwap_dev_pct": 0.0, "flow_toxicity": 0.0, "timeframe": "1H",
            "supertrend": "neutral", "stoch_rsi_k": 50.0, "stoch_rsi_d": 50.0,
            "cvd": 0.0})()
        mock_te.build_report.return_value = type("R", (), {
            "dominant_direction": "neutral", "tf_alignment": 0,
            "atr_pct_avg": 0.5, "brief": ""})()
        mock_ob.analyze.return_value = type("O", (), {"summary": ""})()

        from analysis import data_gatherer
        await data_gatherer.gather("AAPL-USDT-SWAP", FakeConstellation(), FakeConfig())

        mock_ls.assert_not_called()

    crypto_only_tools = {
        "okx__get_funding_rate",
        "okx__get_open_interest",
        "okx__get_crypto_news",
        "okx__get_liquidation_orders",
    }
    for tool in crypto_only_tools:
        assert tool not in call_log, f"Expected {tool} NOT to be called for AAPL, but it was"


@pytest.mark.asyncio
async def test_crypto_calls_all_signals():
    """BTC should fetch all signals including crypto-specific ones."""
    call_log = []

    async def fake_call_tool(name, args):
        call_log.append(name)
        if "candles" in name:
            return "[]"
        return "{}"

    class FakeConstellation:
        def __init__(self):
            self.call_tool = fake_call_tool

    class FakeConfig:
        class llm:
            model = "test"

    with patch("analysis.data_gatherer.db") as mock_db, \
         patch("analysis.data_gatherer.forecaster") as mock_fc, \
         patch("analysis.data_gatherer.technical_expert") as mock_te, \
         patch("analysis.data_gatherer.orderbook_expert") as mock_ob:
        mock_db.get_signal_trend_summary.return_value = ""
        mock_db.get_direction_streak.return_value = 0
        mock_db.record_signal.return_value = None
        mock_fc.forecast = AsyncMock(return_value={})
        mock_fc.format_for_prompt.return_value = ""
        mock_te.analyze.return_value = type("S", (), {"direction": "neutral", "strength": 0.5,
            "rsi": 50, "ema_alignment": "mixed", "macd_signal": "neutral",
            "volume_ratio": 1.0, "atr_pct": 0.5, "bb_position": "middle",
            "ofi": 0.0, "rv_zscore": 0.0, "jump_detected": False,
            "vwap_dev_pct": 0.0, "flow_toxicity": 0.0, "timeframe": "1H",
            "supertrend": "neutral", "stoch_rsi_k": 50.0, "stoch_rsi_d": 50.0,
            "cvd": 0.0})()
        mock_te.build_report.return_value = type("R", (), {
            "dominant_direction": "neutral", "tf_alignment": 0,
            "atr_pct_avg": 0.5, "brief": ""})()
        mock_ob.analyze.return_value = type("O", (), {"summary": ""})()

        from analysis import data_gatherer
        await data_gatherer.gather("BTC-USDT-SWAP", FakeConstellation(), FakeConfig())

    assert "okx__get_funding_rate" in call_log
    assert "okx__get_open_interest" in call_log
    assert "okx__get_crypto_news" in call_log
    assert "okx__get_liquidation_orders" in call_log
