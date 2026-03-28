# Roadmap: Cynosure — Hardening and Feature Upgrade Milestone

## Overview

This milestone hardens a live algorithmic trading daemon and adds four capability areas: safety guards that prevent silent failures from reaching the exchange, strict LLM output validation co-deployed with anomaly alerting, a DataProvider abstraction that isolates the live data path from historical replay, and a backtest engine with improved signal pipeline inputs. The phase order is dictated by dependency chains: safety guards provide the typed exception paths that anomaly alerting instruments, the DataProvider abstraction must be verified against a live cycle before the backtest engine is built on top of it, and the backtest must exercise the fully hardened pipeline.

## Phases

**Phase Numbering:**
- Integer phases (1, 2, 3): Planned milestone work
- Decimal phases (2.1, 2.2): Urgent insertions (marked with INSERTED)

Decimal phases appear between their surrounding integers in numeric order.

- [ ] **Phase 1: Safety Hardening** - Additive guards that eliminate silent failures, race conditions, and unhandled errors before they can reach the exchange
- [ ] **Phase 2: LLM Validation + Anomaly Alerting** - Strict schema enforcement and real-time health monitoring deployed as a single unit
- [ ] **Phase 3: DataProvider Abstraction** - Architectural refactor that isolates the live data path and enables full-pipeline backtest replay
- [ ] **Phase 4: Backtest Engine + Signal Pipeline** - Full-pipeline historical replay with cost modeling, per-signal IC analysis, and three new signal inputs

## Phase Details

### Phase 1: Safety Hardening
**Goal**: The system handles all foreseeable failure modes without silently swallowing errors, blocking indefinitely, or passing bad data to the exchange
**Depends on**: Nothing (first phase)
**Requirements**: SAFE-01, SAFE-02, SAFE-03, SAFE-04, SAFE-05, SAFE-06, SAFE-07, SAFE-08
**Success Criteria** (what must be TRUE):
  1. No bare `except Exception` handler in the codebase swallows `asyncio.CancelledError` or `BaseException` — every exception is either logged and specifically handled or re-raised
  2. A zero or None price value cannot reach the risk engine or order executor — the cycle logs an error and skips the instrument rather than proceeding with bad data
  3. A crashed analysis coroutine cannot hold the ticker analysis lock permanently — the lock times out and releases within the configured window so the next cycle can proceed
  4. A cycle reading the margin ratio and a concurrent update cannot produce a torn read — the snapshot taken at cycle start is the single consistent value used throughout that cycle
  5. An LLM output containing injection payloads cannot be persisted to the database — the value is sanitized before any write
  6. A missing field in `position_meta` produces a logged error and a safe fallback value, not an unhandled `KeyError` that crashes the position monitor
**Plans**: 4 plans
Plans:
- [ ] 01-01-PLAN.md — Test scaffold + LLM sanitisation (SAFE-06) + position_meta safe access (SAFE-07)
- [ ] 01-02-PLAN.md — CancelledError-safe exception handling (SAFE-01) + credentials verification (SAFE-05)
- [ ] 01-03-PLAN.md — Price validation guard (SAFE-02) + ticker lock timeout (SAFE-04)
- [ ] 01-04-PLAN.md — Margin ratio snapshot (SAFE-03) + DA minimum notional (SAFE-08)

### Phase 2: LLM Validation + Anomaly Alerting
**Goal**: The system enforces strict LLM output contracts and surfaces all health anomalies to the operator via Telegram before they silently degrade trading decisions
**Depends on**: Phase 1
**Requirements**: LLM-01, LLM-02, ALRT-01, ALRT-02, ALRT-03
**Success Criteria** (what must be TRUE):
  1. A malformed or incomplete LLM response raises a `ValidationError` and increments the per-instrument failure counter — it is never silently treated as a valid HOLD decision
  2. After N consecutive LLM validation failures for an instrument (N configurable), trading for that instrument is suspended until manually resumed — the operator receives a Telegram alert at the suspension threshold
  3. When more than N exceptions of the same type occur within a rolling M-minute window, the operator receives a Telegram alert with exception type and cycle count before the next cycle runs
  4. When consecutive price fetch failures reach the alert threshold for an instrument, the operator receives a Telegram alert naming the instrument and failure count
  5. When the ticker analysis lock times out or portfolio margin ratio crosses the configured danger threshold, the operator receives a structured Telegram alert with severity tier and context
**Plans**: TBD

### Phase 3: DataProvider Abstraction
**Goal**: The live data path is refactored to accept an injected DataProvider, enabling full-pipeline backtest replay while preserving identical behavior for the live system
**Depends on**: Phase 2
**Requirements**: (internal architectural prerequisite — no standalone v1 requirements; enables BACK-01 through BACK-04 in Phase 4)
**Success Criteria** (what must be TRUE):
  1. After the refactor, a full live analysis cycle completes without behavioral change — the same signals, the same LLM input structure, and the same risk engine output as before the refactor
  2. `data_gatherer.gather()` accepts a `DataProvider` argument — `LiveDataProvider` wraps the existing `constellation` client and `HistoricalDataProvider` satisfies the same interface using pre-loaded OHLCV slices
  3. `HistoricalDataProvider` enforces strict lookahead prevention — data for bar T uses only candles where `open_time < T`, and the in-progress bar at replay time is never exposed
  4. The backtest code path structurally cannot receive a live `constellation` handle — `HistoricalDataProvider` construction does not accept one
**Plans**: TBD

### Phase 4: Backtest Engine + Signal Pipeline
**Goal**: The system can replay historical data through the real signal pipeline to produce validated performance metrics and per-signal predictive power measurements, and three new signal inputs are wired into live synthesis
**Depends on**: Phase 3
**Requirements**: BACK-01, BACK-02, BACK-03, BACK-04, SIG-01, SIG-02, SIG-03
**Success Criteria** (what must be TRUE):
  1. A user can run a full-pipeline historical replay over a date range and receive per-trade P&L, win rate, max drawdown, and Sharpe ratio without any live orders being placed or real ledger entries being written
  2. Backtest P&L calculations deduct OKX taker fees and estimated funding rate carry — the reported profit factor is not inflated by ignoring trading costs
  3. The backtest enforces strict lookahead bias prevention throughout the full pipeline — candle data for bar T is provably unavailable during the decision for bar T
  4. The system reports an information coefficient for each individual signal (EMA cross, RSI level, MACD histogram, OFI imbalance, VWAP deviation) — showing which signals have actual predictive power for the instruments being traded
  5. The LLM synthesis prompt includes funding rate regime (NORMAL / ELEVATED / EXTREME / NEGATIVE), open interest change delta, and volatility regime (ATR percentile vs 30-day history) — and the volatility regime value is also consumed by the risk engine to reduce position sizing in EXTREME_VOL conditions
**Plans**: TBD
**UI hint**: no

## Progress

**Execution Order:**
Phases execute in numeric order: 1 → 2 → 3 → 4

| Phase | Plans Complete | Status | Completed |
|-------|----------------|--------|-----------|
| 1. Safety Hardening | 0/4 | Planning complete | - |
| 2. LLM Validation + Anomaly Alerting | 0/TBD | Not started | - |
| 3. DataProvider Abstraction | 0/TBD | Not started | - |
| 4. Backtest Engine + Signal Pipeline | 0/TBD | Not started | - |
