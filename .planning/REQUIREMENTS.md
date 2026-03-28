# Requirements: Cynosure

**Defined:** 2026-03-25
**Core Value:** Every trade decision must be safe to execute — silent failures, unvalidated LLM outputs, and unhandled errors cannot be allowed to reach the exchange while real money is at risk.

## v1 Requirements

### Safety Hardening

- [ ] **SAFE-01**: System replaces bare `except Exception` handlers with typed exception handlers that never silently swallow `asyncio.CancelledError` or `BaseException` subclasses
- [ ] **SAFE-02**: System validates price values before any order or risk calculation — rejects zero/None prices and does not proceed with stale price data
- [ ] **SAFE-03**: System takes an atomic portfolio snapshot at cycle start — margin ratio check uses a single consistent snapshot, not values that can change mid-cycle
- [ ] **SAFE-04**: Ticker analysis lock has a configurable timeout — a crashed analysis coroutine cannot hold the lock permanently and halt the agent
- [ ] **SAFE-05**: OKX API credentials are loaded from environment at use-time, never cached in module-level globals accessible from process memory
- [ ] **SAFE-06**: LLM output is sanitized before any write to the database — prompt injection payloads cannot be persisted and re-executed
- [ ] **SAFE-07**: All `position_meta[key]` reads are guarded — missing fields raise a logged error and produce a safe fallback, not a KeyError crash
- [ ] **SAFE-08**: Devil's advocate notional reduction is validated against OKX minimum order size before the reduced proposal is passed to execution

### LLM Output Validation

- [ ] **LLM-01**: `_LLMDecision` Pydantic schema has no Optional fields or silent defaults on `action`, `confidence`, `signals_aligned`, or `timeframes_aligned` — missing or malformed responses raise `ValidationError` rather than filling in plausible garbage
- [ ] **LLM-02**: System tracks consecutive LLM validation failures per instrument — after N failures (configurable) trading for that instrument is suspended until manual resume or cycle reset

### Anomaly Alerting

- [ ] **ALRT-01**: System detects exception storms — sends a Telegram alert when more than N exceptions (configurable) occur within a rolling M-minute window across the daemon
- [ ] **ALRT-02**: System alerts on consecutive price fetch failures (N in a row for the same instrument) and on consecutive LLM validation rejections (circuit breaker trigger)
- [ ] **ALRT-03**: System alerts when a ticker analysis lock times out and when portfolio margin ratio crosses the danger threshold (configurable, e.g. <1.30x)

### Backtesting

- [ ] **BACK-01**: System can replay historical OHLCV data through the real signal pipeline (data_gatherer → technical_expert → synthesis → risk engine) without placing any live OKX orders — produces per-trade P&L, win rate, max drawdown, and Sharpe ratio
- [ ] **BACK-02**: Backtest P&L calculations include OKX taker fees and estimated funding rate carry — results are not inflated by ignoring trading costs
- [ ] **BACK-03**: Backtest enforces strict lookahead bias prevention — candle data for bar T is never available during the decision for bar T (open_time < T filter enforced throughout)
- [ ] **BACK-04**: System computes information coefficient (IC) for each individual signal (EMA cross, RSI level, MACD histogram, OFI imbalance, VWAP deviation) — shows which signals have actual predictive power for the instruments being traded

### Signal Pipeline

- [ ] **SIG-01**: Funding rate regime is categorized (NORMAL / ELEVATED / EXTREME / NEGATIVE) and injected into the MarketBrief passed to LLM synthesis
- [ ] **SIG-02**: Open interest change delta (OI momentum) is computed and added to the signal pipeline as a directional momentum proxy
- [ ] **SIG-03**: Volatility regime is computed as current ATR percentile vs 30-day history — EXTREME_VOL regime reduces position sizing (integrates with risk engine)

## v2 Requirements

### LLM Output Validation

- **LLM-V2-01**: LLM validation failure triggers a retry with the failed schema constraints injected back as a correction prompt (instructor-style re-prompting), up to 3 attempts before circuit breaker fires

### Signal Pipeline

- **SIG-V2-01**: CVD (Cumulative Volume Delta) divergence signal — requires aggressor-side taker buy/sell data from OKX trade tape (new MCP tooling needed)
- **SIG-V2-02**: Basis/spot premium signal for perpetuals vs spot

### Backtesting

- **BACK-V2-01**: Walk-forward analysis — out-of-sample validation across rolling time windows (depends on Phase 4 backtest data being collected first)
- **BACK-V2-02**: Simulated position monitor in backtest — trailing stop and breakeven logic applied during replay (complex; deferred after basic replay proven correct)

## Out of Scope

| Feature | Reason |
|---------|--------|
| Multi-exchange support | Requires exchange abstraction layer — OKX only for this milestone |
| Web UI rewrite | FastAPI dashboard exists; no full overhaul planned |
| Cloud LLM as primary | Ollama stays primary; cloud fallback is a future milestone |
| Automated LoRA fine-tuning | Infrastructure exists but training workflow is out of scope |
| HFT / sub-15min cycles | 15-minute APScheduler cadence is deliberate |
| Liquidation heatmap proximity | Requires paid external data; not available via OKX API |
| Sentry self-hosted | Docker dependency may conflict with deployment environment; use rolling-window counter approach instead |

## Traceability

| Requirement | Phase | Status |
|-------------|-------|--------|
| SAFE-01 | Phase 1 | Pending |
| SAFE-02 | Phase 1 | Pending |
| SAFE-03 | Phase 1 | Pending |
| SAFE-04 | Phase 1 | Pending |
| SAFE-05 | Phase 1 | Pending |
| SAFE-06 | Phase 1 | Pending |
| SAFE-07 | Phase 1 | Pending |
| SAFE-08 | Phase 1 | Pending |
| LLM-01 | Phase 2 | Pending |
| LLM-02 | Phase 2 | Pending |
| ALRT-01 | Phase 2 | Pending |
| ALRT-02 | Phase 2 | Pending |
| ALRT-03 | Phase 2 | Pending |
| BACK-01 | Phase 4 | Pending |
| BACK-02 | Phase 4 | Pending |
| BACK-03 | Phase 4 | Pending |
| BACK-04 | Phase 4 | Pending |
| SIG-01 | Phase 4 | Pending |
| SIG-02 | Phase 4 | Pending |
| SIG-03 | Phase 4 | Pending |

**Note:** Phase 3 (DataProvider abstraction) is a prerequisite refactor that unlocks Phase 4. It has no user-facing requirements but is a mandatory dependency for BACK-01 through BACK-04.

**Coverage:**
- v1 requirements: 20 total
- Mapped to phases: 20
- Unmapped: 0 ✓

---
*Requirements defined: 2026-03-25*
*Last updated: 2026-03-25 after initial definition*
