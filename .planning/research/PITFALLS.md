# Domain Pitfalls

**Domain:** Live algorithmic trading system — Python async, OKX perpetuals, local LLM synthesis
**Researched:** 2026-03-25
**Scope:** Upgrade pitfalls for a running system (safety hardening, backtesting, anomaly alerting, LLM validation)

---

## Critical Pitfalls

Mistakes that cause financial loss, silent trade execution errors, or system-wide hangs.

---

### Pitfall 1: `except Exception` Swallows `asyncio.CancelledError`

**Severity:** CRITICAL

**What goes wrong:**
`asyncio.CancelledError` is a subclass of `BaseException`, not `Exception`, since Python 3.8. A bare `except Exception` block does NOT catch it in normal circumstances — BUT a bare `except Exception: pass` or `except Exception: return {}` that catches a CancelledError via re-raise chains, or any catch-and-suppress pattern combined with task cancellation flows, can break asyncio's cancellation contract. More critically: when the bare handlers are replaced with specific exception types, developers often misclassify which exceptions are "expected" and inadvertently convert fail-safe returns (`return {}`) into re-raised exceptions that crash the caller.

**Why it happens:**
The existing codebase's pattern is: catch broad `Exception`, log, return empty dict. This is intentional fail-safe design. If you naively replace all bare excepts with `raise`, every data fetch failure becomes a crash. The refactor must distinguish "expected operational failure" (network timeout, API unavailable) from "logic error that should propagate."

**Consequences:**
- Converting fail-safe handlers to re-raise crashes the 15-minute analysis cycle
- Partial cycle completion leaves position monitor out of sync with state
- In worst case: cycle crashes after an order is placed but before the trade is logged — orphaned position

**Prevention:**
1. Classify each bare except before touching it: "operational failure" (keep fail-safe, add logging) vs "logic error" (should re-raise)
2. Never remove a fail-safe return without confirming the caller handles `None`/exception
3. Keep `except Exception as e: logger.error(...); return {}` pattern for data fetch functions — just add the logging
4. For the lock timeout fix specifically: use `asyncio.wait_for()` with `asyncio.TimeoutError` catch, not a generic except

**Detection:**
- Log entries showing mid-cycle crashes after the fix is deployed
- Positions appearing in OKX with no corresponding DB ledger entry

**Phase:** Safety Track (parallel to features)

---

### Pitfall 2: Backtest Code Directly Imports Live Execution Paths

**Severity:** CRITICAL

**What goes wrong:**
When adding a backtesting framework to an existing live system, the fastest path is reusing the existing pipeline code directly (same `gather()`, same `synthesis.py`, same `risk/` module). This creates a trap: a backtest run that accidentally triggers real order placement. This is not hypothetical — any `asyncio.run()` or `await` that reaches `executor.py` with a real `constellation` handle will place live orders.

**Why it happens:**
Python has no compile-time barrier between "backtest mode" and "live mode." The `CynosureAgent` class or its modules don't distinguish context. A developer threads the real `constellation` client into a backtest call thinking it's read-only (to fetch real candles), not realizing `executor.py` is also imported in that module tree.

**Consequences:**
- Live orders placed with historical parameters (wrong size, wrong price, wrong direction)
- Financial loss immediately upon first backtest run if the guard is missing

**Prevention:**
1. Backtest entry point must NEVER receive a live `constellation` handle — use a dedicated mock/replay data source from the start
2. Create a `BacktestDataProvider` interface that replaces `data_gatherer.gather()` — no path from backtest reaches the real MCP transport
3. Add a top-level guard in `executor.py`: `if self._dry_run: raise RuntimeError("executor called in dry-run/backtest mode")`
4. Backtest runner should initialize with `dry_run=True` enforced at construction time, not as an optional flag

**Detection:**
- Any OKX order appearing during a backtest run
- `executor.py` imports appearing in the backtest module's import tree

**Phase:** Backtesting Framework

---

### Pitfall 3: Zero-Price Validation Added Too Late in the Call Chain

**Severity:** CRITICAL

**What goes wrong:**
Zero-price validation is added as a guard in the analysis layer (e.g., `if price == 0: return`), but the price flows through multiple transformations before reaching `executor.py`. If validation is only added at one point, a zero price introduced by a later transformation step (candle parsing, VWAP computation, or TimesFM output) still reaches the order placement code.

**Why it happens:**
The fix for "validate price before use" is interpreted as "validate at fetch time." But prices are recomputed from candles, aggregated, and synthesized. Zero can re-enter at any intermediate step.

**Consequences:**
- OCO order placed with `sz=0` contracts or with `tp_price=0` — exchange rejects it or places an unintended near-zero stop
- VWAP-based signals computed from zero-anchored prices produce garbage directional signals that pass through to the LLM

**Prevention:**
1. Validate at the final gate: in `executor.py` before calling any OKX tool, assert `entry_price > 0`, `sl_price > 0`, `tp_price > 0`
2. Add validation in `risk/` before sizing — Kelly Criterion with a zero price produces division-by-zero or infinite contracts
3. Also validate in `data_gatherer.gather()` at fetch time (defense in depth), but this is NOT sufficient alone
4. Never use price as a denominator without a prior non-zero guard

**Detection:**
- OKX API returning "invalid order size" or "invalid price" errors
- Risk engine producing anomalously large contract counts (numerically unstable from zero price)

**Phase:** Safety Track

---

### Pitfall 4: Portfolio Refresh Race Condition Fix Introduces New Deadlock

**Severity:** CRITICAL

**What goes wrong:**
The fix for the portfolio refresh race (atomically snapshot margin ratio before cycle proceeds) is typically implemented by adding a mutex lock around the snapshot read. If the lock is not released properly on exception, and the same coroutine that holds the lock is also waiting for cycle completion (which waits for the lock), a deadlock results. The agent hangs permanently with no indication beyond a silent timeout of the 15-minute cycle.

**Why it happens:**
Python's `asyncio.Lock` has had historical bugs with cancellation (bug 27585). The lock enters a permanently acquired state if a `CancelledError` occurs while a coroutine is waiting to acquire it. In Python 3.12 this is largely fixed, but only if `async with lock:` is used — manual `lock.acquire()` / `lock.release()` patterns are still vulnerable to non-release on exception.

**Consequences:**
- Agent stops executing cycles; no new trades, no position management
- Existing open positions continue without trailing stop management (compounding loss)
- Daemon requires manual restart to recover

**Prevention:**
1. Always use `async with lock:` context manager — never manual acquire/release
2. Add the lock timeout via `asyncio.wait_for(lock.acquire(), timeout=30)` with explicit fallback logging
3. Test the lock-failure path: verify that an exception inside the critical section still releases the lock
4. The ticker analysis lock timeout (CONCERNS.md issue 11) MUST use `asyncio.wait_for` not a manual timeout

**Detection:**
- Analysis cycles stopping without error logs
- APScheduler showing missed job executions
- Telegram bot `/state` command returning stale data while the agent appears running

**Phase:** Safety Track

---

### Pitfall 5: LLM Structured Output Validation Rejects Valid Responses Silently

**Severity:** HIGH

**What goes wrong:**
Strict Pydantic validation is added to enforce the full `_LLMDecision` schema. The grammar-constrained decoding (GBNF) already forces syntactically valid JSON from Ollama, but there are known cases where Ollama stops generating tokens mid-JSON without closing braces — the GBNF grammar constraint does not prevent this. The Pydantic schema will raise `ValidationError` on this truncated output. If the validation error handling path silently discards the response and returns a default (e.g., `action="HOLD"`), a real trade signal is lost with no alert.

**Why it happens:**
The existing codebase has precedent for silent defaults (`"No reasoning provided."` fallback in `_LLMDecision`). When strict validation is added, the developer may keep the silent fallback pattern for the `action` field, treating a truncated LLM response as "HOLD" without flagging it as a failure.

**Consequences:**
- Valid LLM trade signals silently dropped
- Consecutive LLM failures accumulate without the anomaly alerting system noticing (if anomaly alerting isn't wired to validation failures)
- False "system healthy" state — Telegram shows no errors while no trades execute

**Prevention:**
1. Validation failure must log at WARNING or ERROR level with the raw LLM response captured
2. Validation failure must increment a failure counter that the anomaly alerting system watches
3. Never treat `ValidationError` as equivalent to a "HOLD" decision — they are distinct states
4. Add `model_config = ConfigDict(strict=True)` to `_LLMDecision` to prevent type coercion masking bad values
5. Wire LLM failure counter directly to Telegram anomaly alerts as part of the same milestone

**Detection:**
- HOLD frequency increases after strict validation is deployed (baseline HOLD rate before deployment)
- Validation error log entries appearing in burst patterns (LLM degradation)

**Phase:** Features Track — LLM validation and anomaly alerting must be deployed together

---

### Pitfall 6: Backtesting With the Full Live Pipeline Inherits Live Side Effects

**Severity:** HIGH

**What goes wrong:**
The PROJECT.md decision to "use full signal pipeline (not simplified replay)" for backtest is architecturally sound but introduces a side-effect risk: the full pipeline writes to SQLite (`db` module), appends to Qdrant vector memory, and calls `constellation` MCP tools. If these side effects are not stubbed out in the backtest runner, a 1-year historical backtest will write 35,000+ fake trade entries to the live trade ledger and embed 35,000 vectors into production Qdrant.

**Why it happens:**
The full pipeline is designed for live use. Side effects are baked into the orchestration layer (`agent.py`), not isolated behind interfaces. A backtest that calls the pipeline directly inherits all side effects.

**Consequences:**
- Live SQLite trade ledger corrupted with synthetic backtest data
- Qdrant semantic memory polluted — future live decisions influenced by historical test trades
- Daily review cycle processes backtest entries as real P&L outcomes

**Prevention:**
1. Backtest runner must pass a null/mock implementation for `db`, `vector_memory`, and `constellation`
2. Use dependency injection rather than module-level imports for these sinks — backtest swaps them out at construction time
3. Backtest SQLite writes should go to a separate isolated database file (`backtest_YYYYMMDD.db`)
4. Never run a backtest against production Qdrant

**Detection:**
- Daily P&L showing unrealistic numbers after backtest runs
- Qdrant collection size jumping by thousands of entries during backtest

**Phase:** Backtesting Framework

---

## Moderate Pitfalls

Mistakes that cause incorrect results, degraded performance, or delayed detection of problems.

---

### Pitfall 7: Anomaly Alerting Floods Telegram on System Startup

**Severity:** MEDIUM

**What goes wrong:**
Anomaly alerting monitors for "exception storms, price fetch failures, lock timeouts." On system startup, there is a brief window where all these counters legitimately spike: the first analysis cycle fetches prices for all tickers simultaneously, the first OKX connection may time out, and the vector memory warm-up causes elevated latency. If alerting thresholds are evaluated immediately at startup, the Telegram bot sends 10–20 false-positive alerts in the first 60 seconds. Developers learn to ignore Telegram alerts, defeating the system's purpose.

**Why it happens:**
Threshold tuning for anomaly detection requires baseline data. Without a warmup period, every metric starts at zero and any activity looks anomalous.

**Prevention:**
1. Add a startup grace period (e.g., 2 full cycles = 30 minutes) before anomaly alerting activates
2. Use rolling window counters (e.g., "5 failures in the last 10 minutes") not cumulative counters
3. Establish a baseline measurement period and alert only when deviation exceeds X standard deviations
4. Test alerting with a deliberately induced failure before deploying to confirm alert fidelity

**Detection:**
- Telegram flooding with "exception" alerts in the first 5 minutes after restart
- On-call fatigue leading to alert dismissal habits

**Phase:** Features Track — Anomaly Alerting

---

### Pitfall 8: Backtest Lookahead Bias Via Multi-Timeframe Data Alignment

**Severity:** HIGH (for backtest validity)

**What goes wrong:**
The signal pipeline uses 15m/1H/4H timeframes. In a backtest, when evaluating a decision at 14:55 (15m bar), the 1H bar "closing at 15:00" is not yet complete — but if the historical data is loaded as full completed candles, the 14:55 decision has access to the 15:00 close price. This is lookahead bias and inflates all backtest P&L figures.

**Why it happens:**
Historical candle data is stored as completed OHLCV bars. A naive replay that says "at time T, use all candles where close_time <= T" uses the current incomplete bar's final close rather than the in-progress bar's current price.

**Consequences:**
- Backtest win rate and Sharpe appear significantly better than live performance
- Signal improvements validated in backtest fail immediately in live deployment
- False confidence in the strategy quality

**Prevention:**
1. The backtest data provider must simulate "what was knowable at time T" — use open_time < T not close_time <= T for candle selection
2. For the current incomplete bar, use only OHLC values available at time T (i.e., treat it as an incomplete bar)
3. TimesFM in backtest must only use candles prior to the decision timestamp — no future candles in its input window
4. Include slippage and taker fee costs in every backtest fill (OKX taker is ~0.05%)

**Detection:**
- Backtest Sharpe ratio significantly higher than any comparable live period
- Win rate in backtest >75% for a strategy with 50–60% live win rate

**Phase:** Backtesting Framework

---

### Pitfall 9: Mutable Position State Dict Mutation During Monitor Iteration

**Severity:** MEDIUM

**What goes wrong:**
CONCERNS.md documents mutable state dicts passed by reference. The position monitor (`position_monitor.py`) iterates over `self._position_meta` while the analysis cycle may write to it. In asyncio, this is a true concurrent mutation risk at any `await` boundary: the monitor coroutine yields at `await`, the analysis cycle runs and modifies `_position_meta`, and the monitor resumes iterating a dict that has changed size — `RuntimeError: dictionary changed size during iteration`.

**Why it happens:**
Python dicts are not thread-safe for iteration + mutation. In asyncio the risk is lower than with threads, but `await` boundaries create interleaving points where this can occur.

**Prevention:**
1. Iterate over `list(self._position_meta.items())` — snapshot before iteration
2. Or use an asyncio-aware copy: `snapshot = dict(self._position_meta)` before the monitoring loop
3. Do not introduce threading.Lock for this — it will deadlock with asyncio (see CONCERNS.md)

**Detection:**
- `RuntimeError: dictionary changed size during iteration` in position_monitor logs
- Positions appearing to "skip" trailing stop updates

**Phase:** Safety Track

---

### Pitfall 10: Devil's Advocate Notional Below Exchange Minimum After Reduction

**Severity:** MEDIUM

**What goes wrong:**
The devil's advocate check in `synthesis.py` can reduce trade notional. CONCERNS.md documents that the reduced notional may fall below OKX's minimum order size. If this is only detected at order placement (OKX returns an error), the system has already consumed LLM synthesis time and passed through the risk engine — the order is simply rejected, logged as an error, and the position is missed. Worse: if the error is caught by a bare except, the rejection is silent.

**Prevention:**
1. Add a minimum notional check in `synthesis.py` AFTER devil's advocate reduction, before returning the proposal
2. OKX perpetuals minimum is 1 contract (instrument-dependent) — check against `config.min_contracts` not a hardcoded value
3. If reduced notional < minimum: either reject the trade entirely or floor it to minimum (pick one policy, document it)
4. The validation must happen before reaching `executor.py` — not as a runtime error at execution time

**Detection:**
- OKX API returning "order size too small" errors
- Trades showing in logs as "proposed" but never appearing in OKX order history

**Phase:** Safety Track

---

### Pitfall 11: Strict LLM Validation Breaks on Qwen Model Version Updates

**Severity:** MEDIUM

**What goes wrong:**
The `_LLMDecision` Pydantic schema is tightly coupled to the current Qwen model's output patterns. When Ollama or the Qwen model is updated (a routine maintenance event), subtle changes in the JSON field names, value formats, or reasoning verbosity can cause validation failures at 100% rate. The system is now harder to operate than before strict validation was added.

**Why it happens:**
Grammar-constrained decoding enforces JSON structure but not semantic content. A model update might change `"action": "BUY"` to `"action": "buy"` or add new optional fields the schema doesn't recognize (with `model_config = ConfigDict(extra='forbid')` this would fail).

**Prevention:**
1. Use `model_config = ConfigDict(extra='ignore')` not `extra='forbid'` — new fields from model updates should not break parsing
2. Add case-insensitive validators for enum fields: `action: Literal["BUY", "SELL", "HOLD"]` with a `mode="before"` validator that uppercases
3. Keep a rollback path: the GBNF grammar + lax Pydantic validation should remain available as a fallback
4. Log model version alongside every validation result to correlate failures with model updates

**Detection:**
- 100% validation failure rate immediately after an `ollama pull` or model update
- All decisions suddenly defaulting to HOLD

**Phase:** Features Track — LLM validation

---

### Pitfall 12: Anomaly Alerting Misses Slow-Burn Failures

**Severity:** MEDIUM

**What goes wrong:**
Anomaly alerting is typically implemented with threshold-based counters: "5 consecutive failures = alert." This catches burst failures but misses slow degradation: the price fetch succeeds but returns stale data 80% of the time, the LLM synthesizes correctly but reasoning quality degrades, or the trailing stop fires 30 seconds late on every cycle. None of these trigger a counter alert.

**Prevention:**
1. Add latency monitoring alongside failure counting: alert on P99 analysis cycle time exceeding 2x baseline
2. Include a "data freshness" check: alert if candle timestamps are more than 2 bars stale at analysis time
3. Monitor margin ratio delta between cycles — if it jumps >5% without a new position, the portfolio refresh race may be active
4. For the current milestone: threshold-based alerts are acceptable, but document known gaps

**Detection:**
- Live performance degrading gradually without any alerts firing
- Manual inspection revealing stale timestamps in candle data

**Phase:** Features Track — Anomaly Alerting

---

## Minor Pitfalls

---

### Pitfall 13: Backtest Performance Metrics Ignore OKX Funding Rate

**Severity:** LOW-MEDIUM (for perpetuals)

**What goes wrong:**
Perpetual futures have an 8-hourly funding rate that can materially affect P&L on multi-day positions. A backtest that ignores funding rate shows all positions as cost-free to hold, significantly overestimating performance for long-biased strategies during bull markets (funding is paid by longs) or short-biased strategies during bear markets.

**Prevention:**
1. Include a funding rate estimate in the backtest P&L calculation — even a flat 0.01% per 8 hours is better than zero
2. For OKX: funding rate data is available via API; fetch it for the backtest period if feasible
3. Document in backtest output whether funding rate is included

**Phase:** Backtesting Framework

---

### Pitfall 14: OKX Credentials in Module Globals Create Process Memory Risk During Deployment

**Severity:** MEDIUM (security, not financial)

**What goes wrong:**
CONCERNS.md documents this. When the daemon is restarted to deploy safety fixes, the process memory is briefly readable during the restart gap. More critically: Python's `gc` and debugging tools (py-spy, memray) can dump module globals. Credentials in module globals appear in these dumps.

**Prevention:**
1. Load credentials from environment at call-time: `os.environ["OKX_API_KEY"]` inside the function, not at module import
2. Do not cache the credential value in any instance variable — re-read from env each time
3. After fixing: verify with `python -c "import okx_module; print(dir(okx_module))"` that no credential names appear

**Phase:** Safety Track

---

### Pitfall 15: Config Hot-Reload Race During Mid-Cycle Parameter Change

**Severity:** LOW

**What goes wrong:**
The `ConfigWatcher` enables hot-reload of `config.yaml`. If the config is reloaded mid-analysis-cycle (between the data gather and the risk engine), the risk parameters in use for sizing may differ from those in use for the EV gate check. Kelly fraction from config_v1 sizes the position, but EV gate threshold from config_v2 passes it — or vice versa. The position is incorrectly sized relative to the live configuration.

**Prevention:**
1. Snapshot the config object at cycle start and use the snapshot throughout the cycle: `cycle_config = copy.copy(self.config)`
2. ConfigWatcher should update a new config object atomically; the cycle uses its snapshot regardless

**Phase:** Safety Track (low priority — existing behavior, not introduced by this milestone)

---

## Phase-Specific Warnings

| Phase Topic | Likely Pitfall | Severity | Mitigation |
|-------------|---------------|----------|------------|
| Safety: bare except fixes | CancelledError handling + converting fail-safe to re-raise | CRITICAL | Classify each handler before touching; additive logging first |
| Safety: zero-price validation | Single-point validation missing downstream recomputed zero | CRITICAL | Validate at executor gate, not only at fetch time |
| Safety: lock timeout | asyncio.Lock deadlock if manual acquire/release | CRITICAL | Always `async with lock`; use `asyncio.wait_for` |
| Safety: portfolio race | New lock creating deadlock | CRITICAL | Test lock failure path explicitly |
| Features: LLM validation | Silent HOLD on ValidationError | HIGH | Wire to anomaly alerting before or at same time |
| Features: LLM validation | Model update breaks 100% of responses | MEDIUM | Use `extra='ignore'`, case-insensitive enum validators |
| Features: anomaly alerting | Startup flood + false positive fatigue | MEDIUM | 2-cycle warmup grace period |
| Features: anomaly alerting | Slow-burn failures not detected | MEDIUM | Add latency metrics alongside failure counters |
| Backtest: framework | Live order placement from backtest | CRITICAL | Mock/null executor enforced at construction time |
| Backtest: framework | Live DB/Qdrant pollution | HIGH | Separate backtest DB, null vector memory |
| Backtest: framework | Lookahead bias in multi-timeframe data | HIGH | open_time < T selection, not close_time <= T |
| Backtest: framework | Missing OKX fee + funding rate | MEDIUM | Flat fee estimate minimum; funding optional |
| Cross-cutting | Mutable state dict mutation during iteration | MEDIUM | Snapshot before iterating `_position_meta` |
| Cross-cutting | Devil's advocate below minimum order size | MEDIUM | Validate in synthesis before reaching executor |

---

## Sources

- Python asyncio CancelledError semantics: [Python docs — Coroutines and Tasks](https://docs.python.org/3/library/asyncio-task.html) — HIGH confidence
- asyncio.Lock cancellation bug: [CPython issue 27585](https://bugs.python.org/issue45390) — HIGH confidence
- GBNF incomplete output failure mode: [Ollama Structured Outputs — Hacker News discussion](https://news.ycombinator.com/item?id=42346344) — MEDIUM confidence
- Pydantic strict mode and default validation: [Pydantic Strict Mode docs](https://docs.pydantic.dev/latest/concepts/strict_mode/) — HIGH confidence
- Backtest lookahead bias and multi-timeframe data leakage: [Quant Nomad — Why live trading is worse than backtests](https://quantnomad.com/why-your-live-trading-is-so-much-worse-than-your-backtests/) — MEDIUM confidence
- Backtest/live shared code coupling: [NautilusTrader Architecture](https://nautilustrader.io/docs/latest/concepts/architecture/) — HIGH confidence
- Backtesting common mistakes: [LuxAlgo — Backtesting Traps](https://www.luxalgo.com/blog/backtesting-traps-common-errors-to-avoid/) — MEDIUM confidence
- Algo trading failure lessons: [LuxAlgo — Lessons from Algo Trading Failures](https://www.luxalgo.com/blog/lessons-from-algo-trading-failures/) — MEDIUM confidence
- CancelledError consumption in asyncio: [Super Fast Python — asyncio CancelledError Consumed](https://superfastpython.com/asyncio-cancellederror-consumed/) — HIGH confidence
- asyncio deadlock patterns: [Super Fast Python — Asyncio Deadlocks](https://superfastpython.com/asyncio-deadlock/) — HIGH confidence
- Codebase-specific concerns: `.planning/codebase/CONCERNS.md` — HIGH confidence (direct inspection)
