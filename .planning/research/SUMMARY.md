# Project Research Summary

**Project:** Cynosure — Hardening and Feature Upgrade Milestone
**Domain:** Live algorithmic trading daemon — Python async, OKX perpetuals, local LLM synthesis
**Researched:** 2026-03-25
**Confidence:** HIGH

## Executive Summary

Cynosure is a production async trading agent that uses a 15-minute cycle pipeline (data gather → LLM synthesis → risk gate → OKX execution) against perpetual futures. This milestone hardens the existing system and adds four capability areas: strict LLM output validation, anomaly alerting, a backtesting framework, and improved signal pipeline inputs. The research consistently confirms that all four areas should be treated as additive layers over the existing pipeline — not rewrites — and that the build order is dictated by safety dependency chains, not feature priority. Safety guards and LLM validation must land before backtesting because the backtest must exercise the hardened pipeline, not the vulnerable one.

The key architectural decision is the `DataProvider` abstraction: a thin protocol that allows `data_gatherer.gather()` to run identically in live and backtest modes without any global flags or mock injection. This is the riskiest refactor in the milestone because it modifies the live data path, but it is also the only design that achieves the goal of full-pipeline replay (which FEATURES.md identifies as table stakes for a meaningful backtest). The abstraction must be backward-compatible: `LiveDataProvider` wraps the existing `constellation` client with zero behavioral change, verified by running a live cycle after the refactor.

The dominant risk is financial loss from insufficient isolation between the live system and the new backtest runner. PITFALLS.md documents two critical failure modes: backtest code reaching the live executor and placing real orders, and full-pipeline replay writing synthetic trades to the live SQLite ledger and Qdrant memory. Both are prevented by the same design principle: dependency injection of null/mock implementations for execution sinks at backtest construction time, enforced by a `dry_run=True` guard in `executor.py`. Additionally, LLM validation and anomaly alerting must be deployed together — deploying strict validation without wiring its failure counter to Telegram creates a false-healthy state where valid signals are silently dropped.

## Key Findings

### Recommended Stack

The milestone requires only six net-new libraries added to an existing Python 3.12 async daemon. The stack choices are conservative and additive. `tenacity` (9.1.4) handles retry with exponential backoff for OKX API calls and Ollama inference. `structlog` (25.5.0) replaces line-oriented logging with async-native structured events bound to per-coroutine context. `sentry-sdk[asyncio]` (2.55.x) provides exception aggregation and deduplication between the exception and the Telegram channel — without it, every raised exception after bare-except removal becomes a flood. `vectorbt` (0.28.4) serves as a statistics engine fed by Cynosure's own signal output, not as a strategy executor, keeping backtesting as validation of the real pipeline. `scipy` provides per-signal hypothesis testing (point-biserial correlation, Mann-Whitney). `instructor` (1.14.5) optionally wraps Ollama with error-feedback retry — unlike blind tenacity retry, it feeds the Pydantic validation error back to the model as context.

**Core technologies:**
- `tenacity` 9.1.4: Async-native retry with exponential backoff — `@retry` decorator handles OKX API transient failures without boilerplate
- `structlog` 25.5.0: Structured async logging with `contextvars` — binds cycle ID/symbol/task to all log entries without passing loggers manually
- `sentry-sdk[asyncio]` 2.55.x: Exception aggregation layer — deduplicates before alerting so strict error handling does not flood Telegram
- `vectorbt` 0.28.4: Vectorized backtest statistics (Sharpe, drawdown, win rate) fed by Cynosure signal output series
- `scipy` latest: Statistical signal validation — `pointbiserialr` and `mannwhitneyu` for information coefficient testing
- `instructor` 1.14.5: LLM validation retry-with-correction — re-prompts with Pydantic error context; complements GBNF grammar
- `pydantic` 2.12.x: Already installed; upgrade to `strict=True` validation on `_LLMDecision` schema
- `asyncio.TaskGroup` + custom exception hierarchy: stdlib (Python 3.11+); structured concurrency and typed error propagation

### Expected Features

**Must have (table stakes):**
- Strict Pydantic validation on every `_LLMDecision` with `strict=True` — no silent default fills on `action`, `confidence`, `signals_aligned`
- Retry on schema rejection (up to 3x) with rejection reason logged and counted — NOT silent HOLD fallback
- Exception storm detection — rolling counter per exception type; Telegram alert on >5 same-type in 10 minutes
- Price fetch failure alerting — alert on >=3 consecutive zero/None prices per instrument
- Lock timeout alerting — analysis lock held beyond configured timeout triggers alert + release
- Consecutive LLM failure alerting — threshold 3 consecutive failures per ticker; halt analysis at 5
- Alert deduplication — 15-minute cooldown per alert type to prevent Telegram flood
- Historical OHLCV ingestion for backtest — OKX candle format compatibility required
- Realistic transaction cost modeling — OKX 0.02% maker / 0.05% taker + funding rate per 8-hour hold
- Lookahead bias prevention — backtest data provider uses `open_time < replay_dt` not `close_time <= replay_dt`
- Full pipeline re-execution option — `use_llm_synthesis` config flag enabling deterministic (fast) or LLM (full) backtest mode
- Core performance metrics — Sharpe, max drawdown, win rate, profit factor, equity curve

**Should have (competitive):**
- `OutputValidator` class in `synthesis.py` — post-`_build_proposal()` gate that hard-rejects invalid action values and soft-rejects placeholder reasoning
- Alert severity tiers (WARNING / CRITICAL) with structured Telegram messages including exception context and cycle number
- Per-signal information coefficient (IC) analysis — Spearman correlation between signal value at bar T and return at T+1
- Funding rate regime categorization — NORMAL / ELEVATED / EXTREME / NEGATIVE classification from existing fetched rate
- OI delta signal — change in open interest relative to recent average reveals positioning acceleration
- Volatility regime classification — ATR percentile vs. 30-day rolling window; LOW/NORMAL/HIGH/CRISIS labels
- Direction streak wiring — `direction_streak` already in `GatherResult`; confirm it reaches the LLM prompt
- Supertrend audit — `TFSignal.supertrend` already computed; verify inclusion in `MarketBrief` construction

**Defer (v2+):**
- Walk-forward validation — requires stable core backtest first; high complexity
- Per-signal IC analysis over rolling windows — requires backtest data collection over time
- Liquidation heatmap proximity — requires paid external data (Coinglass)
- CVD divergence detection — requires OKX trade-aggressor-side data; new MCP tooling needed
- Multi-asset correlation regime — requires rolling candle store across instruments
- Backtest vs. live performance drift detection — requires live ledger comparison infrastructure

### Architecture Approach

The milestone introduces four bounded components with clean seams into the existing pipeline. Safety guards are purely additive modifications to existing files with no new abstractions. The `OutputValidator` is a new class confined to `agent/synthesis.py`. The `AnomalyTracker` is a new module (`monitoring/anomaly_tracker.py`) using pure in-memory counters with async-dispatched Telegram calls. The `DataProvider` protocol refactors the `constellation` parameter in `data_gatherer.gather()` to accept an injected provider, enabling `HistoricalDataProvider` to satisfy the same interface with historical candle slices. The backtest engine (`backtest/backtest_engine.py`) sits entirely outside the live path and never receives a real `constellation` handle.

**Major components:**
1. `DataProvider` protocol (`backtest/data_provider.py`) — common interface for live and backtest data access; `LiveDataProvider` wraps `constellation`; `HistoricalDataProvider` slices pre-loaded OHLCV with strict lookahead prevention
2. `AnomalyTracker` (`monitoring/anomaly_tracker.py`) — O(1) in-memory counters for exception storms, LLM streaks, price failures; Telegram dispatch via `asyncio.create_task()` to avoid hot-path blocking
3. `OutputValidator` (in `agent/synthesis.py`) — post-`_build_proposal()` validation gate; hard-rejects invalid action; increments anomaly counter on failure; returns `None` for caller-level HOLD
4. `BacktestEngine` (`backtest/backtest_engine.py`) — full-pipeline replay using `HistoricalDataProvider`; isolated SQLite; null executor; optional LLM synthesis via config flag

### Critical Pitfalls

1. **Backtest code reaching live executor** — Enforce `dry_run=True` at `BacktestEngine` construction time; add `if self._dry_run: raise RuntimeError(...)` guard in `executor.py`; `HistoricalDataProvider` must never hold a live `constellation` handle
2. **Silent HOLD on LLM ValidationError** — `ValidationError` and a genuine HOLD decision are distinct states; deploy LLM validation and anomaly alerting together; `OutputValidator` must increment the anomaly counter before returning `None`
3. **Backtest pipeline side effects corrupting live data** — Full pipeline replay writes to SQLite ledger and Qdrant memory; inject null/mock implementations for both at backtest construction time; use a separate `backtest_YYYYMMDD.db` file
4. **Lookahead bias in multi-timeframe candle slicing** — `HistoricalDataProvider` must use `open_time < replay_dt` selection; the in-progress bar at replay time must not expose its final close
5. **Bare-except refactoring crashes live cycles** — Classify each handler before touching it: "operational failure" (keep fail-safe + add logging) vs "logic error" (re-raise); removing a fail-safe return without confirming the caller handles `None` will crash the analysis cycle mid-flight

## Implications for Roadmap

Based on combined research, the dependency chain dictates a 4-phase structure. Safety must precede features because the hardened exception paths are what the anomaly tracker instruments. LLM validation and anomaly alerting are co-dependent and must be deployed together. The `DataProvider` abstraction modifies the live data path and belongs in its own phase with explicit verification gates. The backtest engine comes last because it depends on all prior phases.

### Phase 1: Safety Hardening

**Rationale:** Highest-priority per PROJECT.md. Additive modifications only — no new abstractions. These guards provide the typed exception paths that Phase 2 instruments, and the position metadata safety that Phase 3 tests. Fixes must not introduce new failures (see Pitfall 1 — converting fail-safe handlers to re-raise).
**Delivers:** Zero-price validation at executor gate; None vs 0 distinction for price failures; asyncio.Lock managed with `async with` and `wait_for` timeout; position metadata migrated to Pydantic `PositionMeta` model; minimum order size check before execution; config snapshot at cycle start; mutable state dict iteration fixed with list copy
**Addresses:** Zero-price crashes, position metadata KeyErrors, lock deadlocks, portfolio race condition, minimum order rejection, config mid-cycle mutation
**Avoids:** Pitfalls 1, 3, 4, 9, 10 — all Safety Track items
**Research flag:** Standard patterns, well-documented — skip research-phase

### Phase 2: LLM Validation + Anomaly Alerting (deploy together)

**Rationale:** LLM validation surfaces typed failures; anomaly alerting consumes those failure counts. Deploying validation without alerting creates a false-healthy state where signals silently drop (Pitfall 5). Deploying alerting without validation means the tracker instruments bare excepts that were removed in Phase 1 but doesn't yet capture structured LLM failures. They are one deployable unit.
**Delivers:** `OutputValidator` class rejecting invalid action/placeholder reasoning; Pydantic `strict=True` on `_LLMDecision`; retry-with-rejection-logging (max 3); `AnomalyTracker` module with exception storm / LLM streak / price failure / lock timeout counters; Telegram severity tiers with structured context; 2-cycle warmup grace period; 15-minute alert cooldown
**Uses:** `structlog` 25.5.0, `sentry-sdk[asyncio]`, `tenacity` 9.1.4, `instructor` 1.14.5 (optional), `pydantic` 2.12.x strict mode
**Implements:** `OutputValidator` in `synthesis.py`, `monitoring/anomaly_tracker.py`
**Avoids:** Pitfalls 5, 7, 11, 12 — LLM validation and alerting failure modes
**Research flag:** Well-documented patterns for asyncio exception handling and Pydantic validation — skip research-phase; instructor Ollama integration is MEDIUM confidence, verify async path before committing

### Phase 3: DataProvider Abstraction

**Rationale:** This is the riskiest change — it modifies `analysis/data_gatherer.gather()` signature on the live data path. Isolating it as its own phase allows explicit verification (run a live cycle, observe no behavioral change) before the backtest engine is built on top of it. Building the backtest engine in the same phase as this refactor would make it harder to isolate regressions.
**Delivers:** `DataProvider` Protocol; `LiveDataProvider` wrapping `constellation` with identical behavior; `HistoricalDataProvider` with strict lookahead-safe candle slicing; `data_gatherer.gather()` signature change; backward-compatible call site updates in `analyzer.py` and `agent.py`
**Implements:** `backtest/data_provider.py` (foundational for Phase 4)
**Avoids:** Pitfall 2 (live execution from backtest path is structurally impossible once this abstraction is in place)
**Research flag:** Standard event-driven backtest DataHandler pattern — skip research-phase; OKX candle format fidelity between live and historical responses needs explicit verification

### Phase 4: Backtest Engine + Signal Pipeline Improvements

**Rationale:** Depends on Phase 3 (DataProvider), benefits from Phase 2 (OutputValidator already in pipeline). Signal pipeline improvements are included here because they feed the backtest's per-signal IC analysis — validating improved signals is the backtest's primary value.
**Delivers:** `backtest/backtest_engine.py` with full-pipeline replay, isolated SQLite, null executor, null Qdrant; `backtest.use_llm_synthesis` config flag; funding rate cost model; core metrics (Sharpe, drawdown, win rate, profit factor, equity curve); signal improvements: funding rate regime classification, OI delta, volatility regime, direction streak wiring, Supertrend audit; `vectorbt` Portfolio.from_signals() integration; `scipy` per-signal IC analysis
**Uses:** `vectorbt` 0.28.4, `scipy` latest
**Implements:** `backtest/backtest_engine.py`, `backtest/replay_runner.py`, signal improvements in `technical_expert.py` and `data_gatherer.py`
**Avoids:** Pitfalls 2, 6, 8, 13 — backtest isolation and validity pitfalls
**Research flag:** Needs phase-specific research on two open gaps: (1) TimesFM batch inference path in backtest replay; (2) OKX historical funding rate availability for cost modeling. Both are documented as open gaps in ARCHITECTURE.md.

### Phase Ordering Rationale

- Phase 1 before Phase 2: Typed exception paths from safety hardening are the signals that anomaly alerting instruments. Bare excepts generate untyped noise; specific exception types enable per-category counting.
- Phase 2 before Phase 4: The backtest must exercise the hardened pipeline, including the OutputValidator. Backtesting the pre-validation pipeline measures a system that no longer exists.
- Phase 3 before Phase 4: The backtest engine's `HistoricalDataProvider` depends on the DataProvider abstraction. These cannot be built simultaneously without risk of regressions being impossible to isolate.
- Phases 1-3 can overlap in development but should be deployed sequentially: Phase 1 to production first, then Phase 2, then Phase 3 verified against a live cycle, then Phase 4 backtest runs.

### Research Flags

Phases likely needing deeper research during planning:
- **Phase 4 (TimesFM in backtest):** `forecaster.py` runs blocking inference via `asyncio.to_thread()`. In a replay loop over hundreds of days, this may be a throughput bottleneck requiring either batch inference or caching of per-(ticker, date) forecasts. ARCHITECTURE.md flags this explicitly as unresolved.
- **Phase 4 (OKX historical funding rates):** The live MCP pipeline fetches the current funding rate. The `HistoricalDataProvider` cannot replicate this without a dedicated historical data source. Phase decision: mock as neutral (0) or source separately — needs confirmation.

Phases with standard patterns (skip research-phase):
- **Phase 1 (Safety Guards):** All changes are additive guards on well-understood Python patterns. No new libraries.
- **Phase 2 (LLM Validation + Alerting):** asyncio exception handler, Pydantic strict mode, and structlog async patterns are all well-documented by official sources.
- **Phase 3 (DataProvider):** Standard event-driven DataHandler abstraction with established precedent in backtesting frameworks.

## Confidence Assessment

| Area | Confidence | Notes |
|------|------------|-------|
| Stack | HIGH | All six libraries confirmed on PyPI with documented async support. Only `instructor` Ollama integration is MEDIUM — docs confirm the path but async patterns require verification. |
| Features | HIGH | Feature prioritization grounded in PROJECT.md explicit goals. Anti-features are well-justified. Deferred items have clear external dependencies (paid APIs, new MCP tooling). |
| Architecture | HIGH | Component boundaries are derived from direct inspection of existing codebase structure. DataProvider abstraction pattern has strong precedent. Two open gaps explicitly flagged. |
| Pitfalls | HIGH | Critical pitfalls sourced from CPython docs, official asyncio docs, and direct codebase inspection of CONCERNS.md. Backtesting pitfalls from community consensus across multiple sources. |

**Overall confidence:** HIGH

### Gaps to Address

- **TimesFM batch inference in backtest:** Not yet resolved. Phase 4 planning should determine whether to pre-compute forecasts, cache by (ticker, date), or skip TimesFM in deterministic backtest mode. Skipping is viable given the `use_llm_synthesis: false` config path already eliminates the Ollama call.
- **OKX historical funding rate source:** Live MCP provides current rate only. Phase 4 planning must decide between (a) mocking as flat 0.01%/8h estimate, (b) sourcing from OKX REST API for historical funding data, or (c) omitting with explicit note in backtest output. Option (b) requires verifying OKX API endpoint availability.
- **Instructor async path with Ollama:** Confirmed in docs but not battle-tested in this codebase. Before committing to `instructor` in Phase 2, verify the `instructor.from_provider("ollama/...")` async client path against the existing Ollama setup. Fallback: raw Pydantic strict validation + tenacity retry (slightly less smart retry logic but fully understood).
- **Simulated position monitor in backtest:** ARCHITECTURE.md notes that `position_monitor.py` mutates state and calls live prices. Full backtest accuracy requires a `backtest/sim_position_monitor.py` that uses `HistoricalDataProvider` for trailing stop simulation. Scope is TBD for Phase 4; initial backtest may omit trailing stop simulation and document the approximation.

## Sources

### Primary (HIGH confidence)
- Python 3.12 asyncio docs — TaskGroup, ExceptionGroup, Lock cancellation semantics
- Pydantic v2.12 release notes + strict mode docs — `model_validate_json(strict=True)` behavior
- structlog 25.5.0 official docs — async methods, contextvars integration
- Sentry Python SDK docs — AsyncioIntegration pattern
- vectorbt 0.28.4 PyPI + docs — crypto futures fee support, Portfolio.from_signals() interface
- PEP 654 — Exception Groups and ExceptionGroup semantics
- CPython issue 45390 — asyncio.Lock cancellation behavior (confirmed fixed with `async with` in 3.12)

### Secondary (MEDIUM confidence)
- instructor 1.14.5 PyPI + python.useinstructor.com — Ollama integration documented; async path not independently verified
- vectorbt community docs — crypto futures fee model confirmed via community sources
- QuantStart event-driven backtest series — DataHandler abstraction pattern
- LuxAlgo backtesting traps — lookahead bias and multi-timeframe leakage patterns
- 3Commas 2025 backtesting guide — full pipeline replay recommendation
- PyQuant News — information coefficient and Alphalens methodology

### Tertiary (LOW confidence)
- Quant Nomad — live vs. backtest performance divergence causes (single source)
- NautilusTrader architecture docs — used for backtest/live isolation pattern comparison only

---
*Research completed: 2026-03-25*
*Ready for roadmap: yes*
