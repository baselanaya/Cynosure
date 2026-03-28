# Testing

> Test framework, structure, and practices for the Cynosure codebase.

## Current State

**No dedicated test suite exists.** The project has no `tests/` directory and no test files in the project root (excluding `venv/`).

The only testing-related code is `backtest.py` — a backtesting script for validating trading strategies against historical data.

## Backtesting (Primary Validation Method)

### File
- `backtest.py` — standalone backtesting script

### Purpose
- Replays historical market data through the trading logic
- Validates signal generation, position sizing, and exit logic
- Serves as the primary mechanism for validating strategy correctness

### Usage
Run directly against historical OHLCV data to simulate live trading conditions.

## What Should Be Tested (Gaps)

The following areas currently have no automated test coverage:

| Area | Risk Without Tests |
|------|--------------------|
| Signal generation (`analysis/`) | Silent changes to trading signals |
| Position sizing (`risk/rules.py`) | Incorrect order sizes in production |
| Price fetching / API parsing | Zero-price failures not caught early |
| LLM synthesis (`agent/synthesis.py`) | Output format changes break downstream |
| Exit logic (`agent/position_monitor.py`) | Breakeven/trailing stop regressions |
| Config validation (`config.py`) | Invalid configs silently accepted |

## Recommended Testing Approach

Given the algorithmic trading context:

### Unit Tests
- Pure functions in `analysis/` (indicators, signal logic)
- Risk rule calculations (`risk/rules.py`)
- Config parsing and validation (`config.py`)
- Candle parsing utilities

### Integration Tests
- Mock OKX API responses → full signal pipeline
- Position lifecycle: open → breakeven → trailing stop → close
- Ensemble voting with synthetic model outputs

### Framework
- **pytest** — standard Python testing framework
- **unittest.mock** — mock OKX API calls and LLM responses
- **pytest-asyncio** — for async code (coroutines throughout)

### Priority Order
1. Risk rules and position sizing (highest financial risk)
2. Price parsing (zero-price silent failure)
3. Signal generation (strategy correctness)
4. Exit logic (breakeven, trailing stop)

## CI/CD

No CI/CD configuration detected. No `.github/`, `.gitlab-ci.yml`, or similar.

---
*Mapped: 2026-03-25*
