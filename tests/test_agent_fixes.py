# tests/test_agent_fixes.py
import pytest
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch


def test_breakeven_replace_uses_sz_contracts():
    """Breakeven OCO re-place must pass sz_contracts, not re-compute from notional."""
    # We can inspect the call args of constellation.call_tool
    # to verify sz_contracts is passed and notional_usdt is NOT passed.

    call_args_log = []

    async def fake_call_tool(name, args):
        call_args_log.append((name, dict(args)))
        if name == "okx__cancel_pending_algos":
            return '{"cancelled": ["algo-1"]}'
        if name == "okx__place_algo_order":
            return '{"algo_id": "new-algo", "sz": 2.0}'
        if name == "okx__get_funding_rate":
            return '{"funding_rate": 0.0001, "signal": "neutral"}'
        return "{}"

    # Build a minimal position_meta entry with sz_contracts
    position_meta = {
        "BTC-USDT-SWAP": {
            "entry_price":    100000.0,
            "tp_price":       110000.0,
            "notional":       200.0,
            "sz_contracts":   2.0,     # the key we just added
            "breakeven_done": False,
            "opened_at":      0,
        }
    }

    # We import and exercise _run_position_monitor with a mocked portfolio
    # showing BTC +3.5% so breakeven migration triggers.
    portfolio = {
        "positions": {
            "BTC-USDT-SWAP": {
                "side": "long",
                "entry_price": 100000.0,
                "mark_price":  103500.0,
                "liquidation_price": 50000.0,
                "unrealized_pnl_pct": 3.5,
                "size_contracts": 2.0,
                "notional_usdt": 207000.0,
            }
        }
    }

    class FakeConstellation:
        async def call_tool(self, name, args):
            return await fake_call_tool(name, args)

    # Run the position monitor portion — we need to minimally instantiate the agent
    # or call the method directly. Since agent.py is not yet a package, import it.
    import importlib
    agent_mod = importlib.import_module("agent")

    class FakeConfig:
        class trading:
            use_trailing_stop = False
            trail_percent = 2.5
            min_hold_minutes = 60
        class risk:
            min_confidence = 0.75

    class FakeRisk:
        def record_trade(self): pass

    agent_obj = object.__new__(agent_mod.CynosureAgent)
    agent_obj.config = FakeConfig()
    agent_obj.constellation = FakeConstellation()
    agent_obj._position_meta = position_meta
    agent_obj._trail_high = {}
    agent_obj.risk = FakeRisk()
    agent_obj._safe_call_tool = AsyncMock(return_value={})

    # Patch db and _notify so we don't hit real storage or Telegram
    with patch("agent.agent.db") as mock_db, \
         patch.object(agent_obj, "_notify", new=AsyncMock()):
        mock_db.delete_position_meta = MagicMock()
        mock_db.save_position_meta = MagicMock()

        asyncio.run(agent_obj._run_position_monitor(portfolio))

    # Find the place_algo_order call
    algo_calls = [(n, a) for n, a in call_args_log if n == "okx__place_algo_order"]
    assert len(algo_calls) == 1, f"Expected 1 place_algo_order call, got {len(algo_calls)}"

    _, algo_args = algo_calls[0]
    assert "sz_contracts" in algo_args, "sz_contracts must be passed directly"
    assert algo_args["sz_contracts"] == 2.0
    assert "notional_usdt" not in algo_args, "notional_usdt must NOT be in breakeven re-place args"


def test_available_cash_default_is_zero():
    """portfolio.get('cash', X) — X must be 0.0, not portfolio_value.
    If cash key is missing, we must fail safe (0 cash) not fail open (full value)."""
    # After refactor, this logic lives in agent/analyzer.py (process_instrument)
    src = open("agent/analyzer.py").read()
    assert 'portfolio.get("cash", 0.0)' in src or "portfolio.get('cash', 0.0)" in src, \
        "available_cash must default to 0.0 not portfolio_value"
    assert 'portfolio.get("cash", portfolio_value)' not in src, \
        "Found fail-open default: portfolio.get('cash', portfolio_value)"


def test_tf_signals_uses_attribute_lookup():
    """4H gate must look up by timeframe attr, not positional index."""
    # After refactor, this logic lives in agent/analyzer.py (analyze_ticker)
    src = open("agent/analyzer.py").read()
    assert 'tf_signals[2]' not in src, \
        "Positional index tf_signals[2] still present — must use attribute lookup"
    assert 'timeframe == "4H"' in src, \
        'Attribute lookup `timeframe == "4H"` not found'


def test_breakeven_cancel_guard_is_strict():
    """Breakeven re-place must be skipped when cancel returns 0 cancelled algos and no error."""
    # After refactor, this logic lives in agent/position_monitor.py
    src = open("agent/position_monitor.py").read()
    assert 'not cancel_result.get("cancelled")' in src, \
        "Strict cancel guard not found"
