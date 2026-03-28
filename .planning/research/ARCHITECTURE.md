# Architecture Patterns

**Project:** Cynosure — Milestone: Safety Hardening + Feature Upgrade
**Researched:** 2026-03-25
**Dimension:** Architecture integration for backtesting, anomaly alerting, structured output validation, and safety guards

---

## Existing System Summary

The system is a cycle-based async trading agent (APScheduler, 15-min cycles) with this pipeline per instrument:

```
data_gatherer.gather()
  → (MCP: OKX ticker/candles/orderbook) + (technical_expert + forecaster + orderbook_expert)
  → GatherResult { brief, tf_signals, timesfm_1h/4h, atr_pct_avg, tf_alignment, dominant_direction }

analyzer.analyze_ticker()
  → synthesis.run_synthesis()     [LLM call: MarketBrief → _LLMDecision JSON]
  → synthesis.run_ensemble_check()
  → synthesis.run_devils_advocate()
  → signal gates (4H trend, TimesFM dual-bearish, EV check, ATR stops)
  → TradeProposal

risk.RiskEngine.check()           [pre-trade gate: Kelly, limits, circuit breakers]

executor.execute_trade()          [OKX MCP: OCO order placement]
```

The `constellation.py` MCP client is the only route to OKX. All exchange calls go through `constellation.call_tool()`.

---

## Recommended Architecture

### Overview

Four new components, each with a clean seam into the existing system:

```
┌─────────────────────────────────────────────────────────────────────┐
│                          NEW COMPONENTS                              │
│                                                                     │
│  backtest/                    monitoring/                           │
│  ├── data_provider.py         └── anomaly_tracker.py (new)         │
│  │   ├── LiveDataProvider        (hooks into event loop)           │
│  │   └── HistoricalDataProvider                                     │
│  ├── backtest_engine.py (upgrade backtest.py)                       │
│  └── replay_runner.py                                               │
│                                                                     │
│  agent/                       risk/                                 │
│  └── synthesis.py (modify)    └── rules.py (modify: MCP guards)    │
│      └── OutputValidator (new)                                      │
└─────────────────────────────────────────────────────────────────────┘
```

---

## Component Boundaries

### Component 1: DataProvider Abstraction (new: `backtest/data_provider.py`)

**Responsibility:** Replace `constellation.call_tool()` as the data source during backtest replay. Provide a common interface that both live and backtest modes satisfy, so the signal pipeline (`data_gatherer`, `technical_expert`, `forecaster`) is completely unaware of which mode is active.

**Communicates with:**
- `analysis/data_gatherer.py` — injected at call time (not global state)
- `backtest/backtest_engine.py` — instantiates `HistoricalDataProvider` with pre-loaded OHLCV
- `agent/agent.py` — uses `LiveDataProvider` (which wraps the existing `constellation`)

**Interface contract:**

```python
class DataProvider(Protocol):
    async def get_ticker(self, inst_id: str) -> dict: ...
    async def get_candles(self, inst_id: str, bar: str, limit: int) -> list[dict]: ...
    async def get_orderbook(self, inst_id: str, depth: int) -> dict: ...
    async def get_funding_rate(self, inst_id: str) -> dict: ...
    async def get_open_interest(self, inst_id: str) -> dict: ...
    def current_timestamp(self) -> int: ...  # ms since epoch

class LiveDataProvider:
    """Thin wrapper around constellation.call_tool()."""

class HistoricalDataProvider:
    """Slices pre-loaded OHLCV DataFrames to simulate responses for a given replay_dt."""
```

**Why this boundary:** The existing `backtest.py` uses a `FakeMCPClient` that only implements `get_price()`, `get_ohlcv()`, and `get_rsi()`. It bypasses the real technical pipeline entirely. The new `HistoricalDataProvider` must satisfy the full interface that `data_gatherer.gather()` uses so that the real `technical_expert`, `forecaster`, and `orderbook_expert` are exercised during replay.

**Build note:** This is the foundation for the backtest milestone. Nothing else in the backtest stack builds without it.

---

### Component 2: Backtest Engine Upgrade (upgrade `backtest.py` → `backtest/backtest_engine.py`)

**Responsibility:** Replay historical data through the live signal pipeline (gather → synthesis → risk gates) without touching the exchange. Produce `BacktestResult` with P&L, Sharpe, drawdown, win rate, equity curve.

**Communicates with:**
- `backtest/data_provider.py` — `HistoricalDataProvider` injected into `data_gatherer.gather()`
- `analysis/data_gatherer.py` — called directly (same as live mode)
- `agent/synthesis.py` — called directly with `constellation=None` (or a no-op stub for MCP-gated paths)
- `risk/rules.py` — `RiskEngine` instantiated with a clean state per backtest run
- Does NOT touch `constellation.py`, `agent/executor.py`, or `db.py` at runtime

**Key design decision — full pipeline replay vs simplified replay:**

The existing `backtest.py` already uses `technical_expert.analyze()` for signal computation but skips synthesis entirely (no LLM call). The upgrade must thread the real synthesis path through, or accept the known shortcut explicitly. Given `synthesis.run_synthesis()` calls `ollama.chat()` via `asyncio.to_thread()`, full-pipeline replay is feasible but slow (one LLM call per instrument per replay bar). The recommended approach: make synthesis optional per config flag (`backtest.use_llm_synthesis: true/false`), defaulting to the deterministic signal path for fast runs and enabling LLM for validation runs.

**Execution model:**

```
for replay_dt in trading_days:
    provider = HistoricalDataProvider(data, replay_dt)
    for inst_id in watchlist:
        result = await data_gatherer.gather(inst_id, provider, config)
        if use_llm:
            proposal = await synthesis.run_synthesis(...)
        else:
            proposal = _deterministic_proposal_from_result(result)
        proposal = apply_signal_gates(result, proposal, config)
        proposal = risk.check(proposal, sim_portfolio_value, ...)
        if approved: sim_execute(proposal, provider.get_price(inst_id))
```

**What changes in existing code:**
- `analysis/data_gatherer.gather(inst_id, constellation, config)` — `constellation` parameter must become `provider: DataProvider`. Since `data_gatherer` only calls `constellation.call_tool(tool_name, args)`, the swap is a signature change plus `LiveDataProvider.call_tool()` delegating to `constellation.call_tool()`.

---

### Component 3: Anomaly Tracker (new: `monitoring/anomaly_tracker.py`)

**Responsibility:** Instrument the async event loop to detect exception storms, consecutive LLM failures, price fetch failures, lock timeouts, and margin warnings. Route alerts to Telegram without adding latency to the hot path.

**Communicates with:**
- `asyncio` event loop — registered via `loop.set_exception_handler()`
- `interfaces/telegram_bot.py` — calls the existing Telegram alert path (non-blocking)
- `agent/agent.py` — anomaly_tracker initialized at startup, passed into the agent
- `agent/synthesis.py` — synthesis failure counter incremented on `except` branches
- `agent/executor.py` — price validation failure counter incremented on zero/None price

**Architecture: event-loop exception handler + lightweight counters**

The canonical asyncio pattern for monitoring all coroutine exceptions is:

```python
def _make_exception_handler(tracker: "AnomalyTracker"):
    def handler(loop, context):
        exc = context.get("exception")
        msg = context.get("message", "")
        tracker.record_exception(exc, msg, context)
        loop.default_exception_handler(context)  # still log normally
    return handler

loop = asyncio.get_event_loop()
loop.set_exception_handler(_make_exception_handler(tracker))
```

This fires on ALL unhandled coroutine exceptions at zero latency cost to the hot path — the handler runs only when an exception is already propagating.

**Counter model (in-memory, no I/O on hot path):**

```python
@dataclass
class AnomalyTracker:
    _exception_window: deque[float]  # timestamps, rolling 5-min window
    _llm_failure_streak: int
    _price_failure_streak: int
    _last_alert_ts: dict[str, float]  # throttle: alert_type -> last sent ts

    def record_exception(self, exc, msg, context): ...    # O(1)
    def record_llm_failure(self, inst_id: str): ...       # O(1)
    def record_llm_success(self, inst_id: str): ...       # O(1), resets streak
    def record_price_failure(self, inst_id: str): ...     # O(1)
    async def maybe_alert(self, alert_type: str, detail: str): ...  # throttled, async
```

**Alert triggers:**
- Exception storm: >5 exceptions in rolling 5-minute window → Telegram alert
- LLM failure streak: >=3 consecutive `run_synthesis` failures → alert (already retries 3x internally before counting)
- Price fetch failure: >=3 consecutive zero/None prices for same ticker → alert
- Lock timeout: analysis lock held > configured timeout → alert
- Margin warning: already exists in `agent.py` — `anomaly_tracker.record_margin_warning()` integrates

**Latency impact:** The `record_*` methods are pure in-memory deque/counter operations (O(1), no I/O). `maybe_alert()` is `async` and called with `asyncio.create_task()` so it never blocks the analysis cycle. Alert throttle prevents Telegram flood (min 5 min between same-type alerts).

**What changes in existing code:**
- `agent/agent.py`: pass `anomaly_tracker` to `analyzer.process_instrument`; call `tracker.record_exception` in existing `except` branches
- `agent/synthesis.py`: `run_synthesis` already has a retry loop — call `tracker.record_llm_failure(inst_id)` on exhausted retries, `tracker.record_llm_success(inst_id)` on success
- `agent/executor.py`: `get_current_price` returns 0 on failure — add `tracker.record_price_failure(inst_id)` before returning 0
- `main.py`: register the event-loop exception handler at startup

---

### Component 4: Strict Output Validator (modify `agent/synthesis.py`)

**Responsibility:** Enforce that a `TradeProposal` created from an LLM response has all required fields present and within bounds — reject (never silently fill defaults for) fields that the risk engine depends on.

**Communicates with:**
- `agent/synthesis.py` — validation runs between `_build_proposal()` and returning to `analyze_ticker()`
- `risk/rules.py` — `TradeProposal` is the validated output; risk engine relies on `action`, `confidence`, `signals_aligned`
- `monitoring/anomaly_tracker.py` — validation failures increment LLM failure counter

**What already exists:**
- `_LLMDecision` Pydantic model enforces schema on the raw LLM JSON (HIGH confidence)
- `_build_proposal()` maps `_LLMDecision` fields to `TradeProposal`
- `TradeProposal` is a plain dataclass with defaults — no post-construction validation

**The gap:** `_build_proposal()` sets `confidence=0.0` unconditionally, and `signals_aligned` defaults to 0 on parse failure. A `TradeProposal(action="BUY", confidence=0.0)` passes through synthesis and reaches the risk engine where it will be rejected by the `min_confidence` gate — but only after going through the full pipeline. There is no explicit rejection at the synthesis boundary for structurally incomplete responses.

**Recommended validation layer — `OutputValidator` class:**

```python
class OutputValidator:
    """
    Post-parse validation layer between _LLMDecision and TradeProposal.

    Validates fields that are:
    (a) required for safe downstream behavior, and
    (b) cannot be filled by defaults without creating a silent failure.

    Fields with safe defaults (stop_loss_pct, take_profit_pct) are
    recomputed deterministically in analyze_ticker — NOT validated here.
    """

    def validate(self, proposal: TradeProposal, raw_decision: _LLMDecision) -> ValidationResult:
        errors = []
        if raw_decision.action not in ("BUY", "SELL", "SELL_ALL", "HOLD"):
            errors.append("action field invalid or missing")
        if raw_decision.reasoning == "No reasoning provided." or len(raw_decision.reasoning) < 10:
            errors.append("reasoning absent — default placeholder detected")
        return ValidationResult(valid=len(errors) == 0, errors=errors)
```

**Placement in pipeline:**

```
_LLMDecision (Pydantic, schema-enforced)
    |
_build_proposal()
    |
OutputValidator.validate()   <- NEW: reject or flag here
    |  (if rejected: return None, increment anomaly counter)
TradeProposal -> analyze_ticker gates -> risk.check() -> executor
```

**Key principle (from PROJECT.md):** "Strict LLM structured output validation — enforce full Pydantic schema, reject incomplete responses, never silently fill defaults." The validator should hard-reject (return `None`) when action is not one of the four valid values, and soft-reject (downgrade to HOLD + log) when reasoning is a placeholder. This matches the existing retry-with-error-feedback approach in `run_synthesis` — rejections here happen after all retries are exhausted.

---

### Component 5: Safety Guards (modify existing files — not new components)

**Responsibility:** Error handling middleware in existing hot-path functions. Not a new module — these are targeted modifications.

**Locations and changes:**

**`agent/executor.py` — `get_current_price()`:**
```
CURRENT: returns 0.0 on exception (bare except, logged as debug)
CHANGE:  return None instead of 0.0 for "no data" vs "fetch failed"
         caller in analyzer.py guards: if price is None or price <= 0: abort
         increment anomaly_tracker.record_price_failure()
```

**`agent/executor.py` — `safe_call_tool()` (MCP middleware):**
```
CURRENT: try/except returns {} on any error
CHANGE:  distinguish timeout (asyncio.TimeoutError) from tool error (mcp.McpError)
         from unexpected (Exception); log with different severity;
         add asyncio.wait_for() wrapper with configurable timeout (default 10s)
```

**`agent/position_monitor.py` — position metadata access:**
```
CURRENT: accesses position_meta[inst_id]["key"] directly
CHANGE:  guard all dict accesses with .get() + explicit None checks
         log warning with field name when expected field is absent
```

**`risk/rules.py` — TradeProposal validation pre-execution:**
```
CURRENT: Kelly notional and devil's advocate notional reduction not checked against
         exchange minimum order size
CHANGE:  add minimum order size check (from config.trading.min_order_notional)
         before calling check(); reject with RejectionReason if below minimum
```

**`agent/agent.py` — portfolio refresh race condition:**
```
CURRENT: portfolio fetched at cycle start; positions mutated during cycle;
         portfolio value may be stale when second instrument is sized
CHANGE:  snapshot portfolio_value atomically before parallel instrument processing;
         use the snapshot throughout the cycle; refresh only after a trade executes
         (already partially done in process_instrument — normalize the pattern)
```

---

## Data Flow: New Features in Existing Pipeline

### Backtesting Data Flow

```
main.py --backtest flag
    |
    v
BacktestEngine.run(tickers, start, end, capital)
    |
    +-- HistoricalDataProvider(ohlcv_data, replay_dt)
    |       | injected as "constellation" parameter (via DataProvider protocol)
    +-- data_gatherer.gather(inst_id, provider, config)
    |       | same code as live
    +-- [optional] synthesis.run_synthesis(...)
    |       | same LLM call as live (if backtest.use_llm_synthesis=true)
    +-- apply_signal_gates(result, proposal, config)
    |       | same gates as analyzer.py (4H trend, EV, ATR)
    +-- risk.RiskEngine.check(proposal, sim_portfolio_value)
    |       | same risk engine, clean state
    +-- SimulatedExecution(fill_price, slippage)
            |
        BacktestResult { equity_curve, trades, Sharpe, drawdown }
```

**Critical invariant:** `HistoricalDataProvider` must not expose data from `replay_dt+1` or later (lookahead bias prevention). The candle slice must be `df[df.index <= replay_dt].tail(N)`.

### Anomaly Alerting Data Flow

```
asyncio event loop
    +-- set_exception_handler(anomaly_tracker.handler)  [registered at startup]

analysis cycle (every 15 min)
    +-- synthesis.run_synthesis()
    |       +-- on retry exhaustion: tracker.record_llm_failure(inst_id)
    |       +-- on success:          tracker.record_llm_success(inst_id)
    |
    +-- executor.get_current_price()
    |       +-- on None/0 return:    tracker.record_price_failure(inst_id)
    |
    +-- agent.run_analysis_cycle()
            +-- on margin < 1.20x:  tracker.record_margin_warning(ratio)

AnomalyTracker (background)
    +-- check thresholds (rolling window, streak counters)
            +-- asyncio.create_task(telegram_alert(msg))  [non-blocking]
```

### Structured Output Validation Data Flow

```
synthesis.run_synthesis()
    |
    +-- ollama.chat() -> raw JSON
    +-- _repair_json() -> repaired string
    +-- _LLMDecision(**data)  [Pydantic, schema-enforced]     <- existing
    |       +-- ValidationError -> retry loop (up to 3x)
    |
    +-- _build_proposal(inst_id, decision.model_dump())        <- existing
    |
    +-- OutputValidator.validate(proposal, decision)           <- NEW
            +-- valid:   return proposal to analyze_ticker
            +-- invalid: tracker.record_llm_failure(inst_id)
                         log warning with specific field failures
                         return None (caller treats as HOLD)
```

---

## Suggested Build Order

Build order is determined by dependencies and risk to the live system:

### Order 1: Safety Guards (no new files, modifications only)

**Why first:** These are the highest-priority items per PROJECT.md. Each is an additive guard (`.get()` calls, None checks, timeout wrappers). They do not change data flow — they only add error paths that previously fell through silently. Zero new abstractions to stabilize before adding features.

**Files to modify:**
- `agent/executor.py` — price guard, MCP timeout, None vs 0 distinction
- `agent/position_monitor.py` — metadata field guards
- `risk/rules.py` — minimum order size check pre-execution

**Verification:** Can be tested by running a single live cycle and observing logs; no backtest infrastructure needed.

---

### Order 2: Structured Output Validator (new class, modify synthesis.py)

**Why second:** Self-contained within `agent/synthesis.py`. Does not depend on anomaly tracker or backtest engine. The `OutputValidator` class + `ValidationResult` dataclass can be added and tested against saved LLM response fixtures without touching the live cycle.

**Files to create/modify:**
- `agent/synthesis.py` — add `OutputValidator`, `ValidationResult`; insert validate call after `_build_proposal()`

**Verification:** Can be unit-tested against the `_LLMDecision`/`TradeProposal` types without a live LLM. Write `tests/test_output_validator.py`.

---

### Order 3: Anomaly Tracker (new module, light hooks into existing files)

**Why third:** Depends on having clean exception paths (Order 1) so the tracker receives well-typed failures rather than bare exceptions. Depends on `synthesis.py` having explicit failure points (Order 2 surfaces them). The tracker itself is pure in-memory and easy to add incrementally.

**Files to create/modify:**
- `monitoring/anomaly_tracker.py` — new module
- `main.py` — register event-loop handler at startup
- `agent/agent.py` — pass tracker into process_instrument
- `agent/synthesis.py` — call `tracker.record_llm_failure/success`
- `agent/executor.py` — call `tracker.record_price_failure`

**Verification:** Can be unit-tested with mock asyncio loop. Integration test: trigger a deliberate LLM failure and verify Telegram alert fires.

---

### Order 4: DataProvider Abstraction (new module, requires data_gatherer modification)

**Why fourth:** This is the riskiest change in the milestone — it requires modifying `data_gatherer.gather()` to accept a `DataProvider` instead of `constellation` directly. This touches the live data path. The modification must be backward-compatible: `LiveDataProvider` wraps `constellation` and preserves the exact existing behavior.

**Files to create/modify:**
- `backtest/data_provider.py` — new module (`DataProvider` Protocol, `LiveDataProvider`, `HistoricalDataProvider`)
- `analysis/data_gatherer.py` — change signature: `gather(inst_id, provider: DataProvider, config)` where `LiveDataProvider` wraps `constellation`
- `agent/analyzer.py` — pass `LiveDataProvider(constellation)` at call site
- `agent/agent.py` — pass `LiveDataProvider(constellation)` at call site

**Verification:** The live system must be unaffected. `LiveDataProvider.call_tool()` delegates to `constellation.call_tool()` with identical arguments. Test: run one live cycle after the refactor; observe no behavioral change.

---

### Order 5: Backtest Engine Upgrade (replaces backtest.py logic)

**Why last:** Depends on `DataProvider` (Order 4) and benefits from having the output validator (Order 2) already in the pipeline. The upgrade can be done as a parallel new file (`backtest/backtest_engine.py`) while keeping the old `backtest.py` as fallback until the new engine is validated.

**Files to create/modify:**
- `backtest/` directory — new package
- `backtest/__init__.py`
- `backtest/data_provider.py` (from Order 4, already exists)
- `backtest/backtest_engine.py` — full-pipeline replay engine
- `backtest/replay_runner.py` — CLI entry point, replaces `backtest.py` `__main__`
- `backtest.py` — keep temporarily; deprecate once new engine validated

**Verification:** Run against known historical period, compare BacktestResult to the old `backtest.py` output. Divergences indicate where new pipeline gates reject signals the old simplified engine passed.

---

## Integration Points: Existing Files to Modify vs New Files

### Modify (existing files, additive changes only)

| File | Change Type | Risk |
|------|-------------|------|
| `analysis/data_gatherer.py` | Parameter type change (`constellation` → `provider: DataProvider`) | MEDIUM — live data path; must be backward-compatible |
| `agent/analyzer.py` | Pass `LiveDataProvider(constellation)` instead of `constellation` | LOW — one-line change at call site |
| `agent/synthesis.py` | Add `OutputValidator` class; insert validate call after `_build_proposal()` | LOW — additive validation step |
| `agent/executor.py` | Price guard (None vs 0), MCP timeout wrapper, anomaly counter calls | LOW — error-path only changes |
| `agent/position_monitor.py` | `.get()` guards on all `position_meta[key]` accesses | LOW — additive guards |
| `agent/agent.py` | Pass `anomaly_tracker` into `process_instrument`; register event-loop handler | LOW — additive wiring |
| `risk/rules.py` | Minimum order size check before `kelly_notional` result is used | LOW — additive gate |
| `main.py` | Register anomaly tracker exception handler at startup | LOW — startup hook only |

### New Files

| File | Purpose |
|------|---------|
| `backtest/data_provider.py` | `DataProvider` Protocol + `LiveDataProvider` + `HistoricalDataProvider` |
| `backtest/backtest_engine.py` | Full-pipeline replay engine (replaces `backtest.py` logic) |
| `backtest/replay_runner.py` | CLI entry point for backtest runs |
| `monitoring/anomaly_tracker.py` | Exception storm detection, LLM/price failure counters, Telegram routing |
| `tests/test_output_validator.py` | Unit tests for `OutputValidator` |
| `tests/test_anomaly_tracker.py` | Unit tests for counter logic and alert throttling |
| `tests/test_data_provider.py` | Unit tests for `HistoricalDataProvider` (candle slicing, no lookahead) |

---

## Anti-Patterns to Avoid

### Anti-Pattern 1: Global Mode Flag

**What:** Adding a `BACKTEST_MODE = True` global to config or a module-level flag that conditionally branches behavior inside `data_gatherer`, `synthesis`, etc.

**Why bad:** Global flags create hidden coupling between unrelated components. Testing requires monkeypatching globals. The live system is at risk every time a test accidentally leaves `BACKTEST_MODE=True`.

**Instead:** Inject `DataProvider`. The `data_gatherer` function has no knowledge of whether it is in backtest or live mode — it asks the provider for data and gets candles back either way.

---

### Anti-Pattern 2: Mocking the Entire Constellation

**What:** Replacing `constellation` with a mock object during backtest that returns hardcoded test data.

**Why bad:** Mock responses don't exercise the real `technical_expert` parsing logic. Candle format mismatches between mock and real OKX responses are a known fragile area (noted in PROJECT.md under "Known fragile areas"). If the mock doesn't reproduce the exact OKX candle schema, the backtest will silently produce different signal output than live.

**Instead:** `HistoricalDataProvider` returns data in the exact same format as OKX MCP responses. It constructs the dict with OKX field names (`ts`, `o`, `h`, `l`, `c`, `vol`) so that `technical_expert.parse_candles()` runs the same code path in both modes.

---

### Anti-Pattern 3: Blocking Async Alert Dispatch

**What:** Calling `telegram_bot.send_alert()` synchronously inside the exception handler or `record_*` methods.

**Why bad:** The exception handler runs on the event loop. Any I/O inside it — including an HTTP call to Telegram — blocks the loop. The health monitor would add the latency it is trying to measure.

**Instead:** `record_*` methods are synchronous and O(1). Alert dispatch uses `asyncio.create_task()` from inside `maybe_alert()` which is called async. The `anomaly_tracker` stores a reference to the event loop at init time and uses `loop.call_soon_threadsafe()` if called from a sync context.

---

### Anti-Pattern 4: ValidationError as Silent Default

**What:** Catching `ValidationError` from `_LLMDecision` and returning a `TradeProposal` with `action="HOLD"` and all fields at defaults, without logging or counting.

**Why bad:** Silent defaults on validation failure have caused undetected bad trades (PROJECT.md Key Decisions). The existing `_parse_decision()` function has this problem at step 5 (regex field extraction returns HOLD on action match failure). Any path through synthesis that reaches `_parse_decision()` as a last resort must explicitly log "validation fallback used" at WARNING level.

**Instead:** `OutputValidator` distinguishes between:
- Structurally complete response with action=HOLD (correct behavior, no alert)
- Structurally incomplete response where HOLD is a fallback (should alert after N consecutive occurrences)

---

## Scalability Considerations

| Concern | Current (live, 1 cycle = N instruments) | With Backtest (hundreds of days) | Mitigation |
|---------|----------------------------------------|----------------------------------|------------|
| LLM synthesis throughput | ~3-5s per instrument, parallel across watchlist | If LLM enabled: N_instruments × N_days calls | `use_llm_synthesis` config flag; deterministic mode for long runs |
| Historical data memory | N/A | Full OHLCV for all tickers loaded into RAM | Load lazily per ticker; or use chunked replay windows |
| Anomaly tracker memory | N/A | Counters are O(1) regardless of backtest length | Deque with maxlen; no growth |
| OKX candle resolution | 15m/1H/4H from live MCP | Daily bars from yfinance (current approach) | `HistoricalDataProvider` can simulate sub-daily bars from daily OHLCV using synthetic intrabar logic (future improvement) |
| TimesFM inference in backtest | Async, runs per cycle via asyncio.to_thread | One inference call per (ticker, replay_day) | Pre-compute and cache forecasts per date; or skip in deterministic mode |

---

## Confidence Assessment

| Area | Confidence | Notes |
|------|------------|-------|
| DataProvider abstraction boundary | HIGH | Standard event-driven backtest pattern; matches what QSTrader/Zipline do; fits the existing `constellation` call interface |
| Asyncio exception handler pattern | HIGH | `loop.set_exception_handler()` is documented Python stdlib; `add_done_callback` for fire-and-forget tasks is the canonical pattern |
| Output validator placement | HIGH | The gap between `_LLMDecision` (schema-enforced) and `TradeProposal` (dataclass with defaults) is clearly visible in `synthesis.py`; the validator seam is well-defined |
| Safety guard specifics | HIGH | Each guard is identified from a specific code location and failure mode in the existing codebase |
| Backtest full-pipeline accuracy | MEDIUM | TimesFM neural forecasting in `forecaster.py` uses serialized inference that blocks `gather()` via `asyncio.to_thread`. In backtest mode, forecasts over daily bars may produce different signals than live 15m cycles. Flag for phase-specific investigation |
| yfinance daily-bar limitation | MEDIUM | Current `backtest.py` uses daily OHLCV from yfinance, which cannot replicate intraday signal conditions. Full-pipeline backtest with daily bars will produce structurally different `tf_signals` than live 15m+1H+4H candles. This is a known approximation, not a bug |

---

## Open Gaps for Phase-Specific Research

1. **TimesFM in backtest mode:** `forecaster.py` runs inference that is invoked from `data_gatherer.gather()` via `asyncio.to_thread()`. In a backtest replay loop iterating over hundreds of days, this could be a significant bottleneck. Phase-specific research: is there a batch inference path, or should TimesFM forecasts be pre-computed and cached per (ticker, date)?

2. **OKX funding rate history:** The live pipeline fetches the current funding rate via MCP. `HistoricalDataProvider` cannot replicate funding rate history without a dedicated historical data source. Phase decision: mock funding rate as neutral (0) in backtest, or source historical data separately?

3. **Position monitor in backtest:** The current `position_monitor.py` mutates `position_meta` in-place and checks live prices via constellation. The backtest engine needs a simulated position monitor (trailing stop, stale exit) that uses `HistoricalDataProvider` prices. This is likely a separate `backtest/sim_position_monitor.py` — scope TBD.

---

## Sources

- [Event-Driven Backtesting with Python — QuantStart](https://www.quantstart.com/articles/Event-Driven-Backtesting-with-Python-Part-I/) — DataHandler abstraction pattern (MEDIUM confidence, web search only)
- [Asyncio Event Loop Exception Handler — Super Fast Python](https://superfastpython.com/asyncio-event-loop-exception-handler/) — `loop.set_exception_handler()` pattern (HIGH confidence, matches stdlib docs)
- [How to ensure asyncio task exceptions always get logged — Quantlane](https://quantlane.com/blog/ensure-asyncio-task-exceptions-get-logged/) — `add_done_callback` + strong reference pattern (MEDIUM confidence, web search only)
- [Coroutines and tasks — Python 3.14 docs](https://docs.python.org/3/library/asyncio-task.html) — authoritative on Task exception propagation (HIGH confidence)
- [Pydantic LLM validation — pydantic.dev](https://pydantic.dev/articles/llm-validation) — LLM output validation patterns (HIGH confidence, official source)
- [A Practical Guide on Structuring LLM Outputs with Pydantic — DEV Community](https://dev.to/devasservice/a-practical-guide-on-structuring-llm-outputs-with-pydantic-50b4) — validation layer patterns (MEDIUM confidence)
- [Trading Frameworks — pytrade.org](https://docs.pytrade.org/trading) — live/backtest mode separation patterns (MEDIUM confidence)

---

*Architecture research: 2026-03-25*
