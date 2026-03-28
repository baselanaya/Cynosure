# tests/test_okx_mcp.py
import pytest
from unittest.mock import MagicMock, patch

# Import the internal function directly (okx_mcp runs as a subprocess normally,
# but we can import and unit-test the pure Python functions).
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


def test_place_algo_order_accepts_sz_contracts():
    """When sz_contracts is provided, _compute_sz must NOT be called."""
    import exchange.okx_mcp as mcp

    captured_calls = []

    def fake_place_algo(**kwargs):
        captured_calls.append(kwargs)
        return {"code": "0", "data": [{"algoId": "test-id", "sCode": "0", "sMsg": ""}]}

    with patch.object(mcp, "tradeAPI") as mock_trade, \
         patch.object(mcp, "_compute_sz") as mock_compute_sz:
        mock_trade.place_algo_order.side_effect = fake_place_algo
        mock_compute_sz.return_value = 999  # should NOT be called

        result = mcp._place_algo_order({
            "inst_id":       "BTC-USDT-SWAP",
            "side":          "sell",
            "sz_contracts":  2.0,            # direct size — bypass notional
            "sl_trigger_px": 95000.0,
            "tp_trigger_px": 105000.0,
            "td_mode":       "isolated",
        })

    mock_compute_sz.assert_not_called()
    assert result.get("sz") == 2.0
    assert result.get("algo_id") == "test-id"
    assert len(captured_calls) == 1
    assert captured_calls[0]["sz"] == "2.0"


def test_place_algo_order_notional_path_unchanged():
    """When sz_contracts is absent, notional_usdt+price path still works."""
    import exchange.okx_mcp as mcp

    with patch.object(mcp, "tradeAPI") as mock_trade, \
         patch.object(mcp, "_compute_sz", return_value=3.0) as mock_compute_sz:
        mock_trade.place_algo_order.return_value = {
            "code": "0", "data": [{"algoId": "a2", "sCode": "0", "sMsg": ""}]
        }

        result = mcp._place_algo_order({
            "inst_id":       "BTC-USDT-SWAP",
            "side":          "sell",
            "notional_usdt": 300.0,
            "price":         100000.0,
            "sl_trigger_px": 95000.0,
            "tp_trigger_px": 105000.0,
        })

    mock_compute_sz.assert_called_once_with("BTC-USDT-SWAP", 300.0, 100000.0)
    assert result.get("sz") == 3.0


def test_place_algo_order_missing_sizing_params():
    """When neither sz_contracts nor notional_usdt+price provided, return error dict."""
    import exchange.okx_mcp as mcp

    result = mcp._place_algo_order({
        "inst_id":       "BTC-USDT-SWAP",
        "sl_trigger_px": 95000.0,
        "tp_trigger_px": 105000.0,
    })

    assert "error" in result
    assert "sz_contracts" in result["error"] or "notional_usdt" in result["error"]
