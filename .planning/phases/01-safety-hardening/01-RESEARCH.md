# Phase 1: Safety Hardening — Research

**Researched:** 2026-03-25
**Domain:** Python asyncio safety patterns, exception handling, input validation, sanitisation, defensive data access
**Confidence:** HIGH

---

<phase_requirements>
## Phase Requirements

| ID | Description | Research Support |
|----|-------------|------------------|
| SAFE-01 | Replace bare `except Exception` handlers — never silently swallow `asyncio.CancelledError` or `BaseException` subclasses | Exception hierarchy section: `CancelledError` is a `BaseException` since Python 3.8; typed handlers pattern documented |
| SAFE-02 | Validate price values before any order or risk calculation — reject zero/None prices | Price validation pattern: `_get_price()` in data_gatherer returns `0.0` on failure; callers must gate on `> 0` |
| SAFE-03 | Atomic portfolio snapshot at cycle start — margin ratio check uses a single consistent snapshot | Snapshot pattern: `_margin_ratio` is an instance attr set during `_refresh_portfolio()`; must not be re-read mid-cycle |
| SAFE-04 | Ticker analysis lock has a configurable timeout — a crashed coroutine cannot hold the lock permanently | `asyncio.wait_for` pattern for lock acquisition documented; current `_analysis_in_progress` set has no timeout path |
| SAFE-05 | OKX API credentials loaded from environment at use-time, never cached in module-level globals | `config.py` already resolves via env vars at load time; MCP server `env` block in YAML may embed resolved values at startup — verify |
| SAFE-06 | LLM output sanitised before any write to the database — prompt injection payloads cannot be persisted | DB write path in `db.record_trade()` writes `reasoning` field; sanitisation layer needed before the call |
| SAFE-07 | All `position_meta[key]` reads guarded — missing fields produce logged error + safe fallback, not KeyError | `position_monitor.py` uses `.get()` in most places but raw subscript `meta["opened_at"]` exists in paths; full audit documented |
| SAFE-08 | DA REDUCE_SIZE notional validated against OKX minimum order size before reduced proposal is passed to execution | DA applies `size_reduction_factor = 0.6` in synthesis; the resulting notional is checked by Kelly post-facto but the DA-reduced value could fall below `min_order_notional` before the Kelly floor is applied |
</phase_requirements>

---

## Summary

Phase 1 is purely additive safety hardening on an existing live Python asyncio trading daemon. No architectural changes — every fix is a guard, validator, or re-raise added to existing code paths. The codebase already uses `try/except Exception` broadly, but none of those handlers re-raise or test for `asyncio.CancelledError` / `BaseException`, which means cooperative cancellation and keyboard-interrupt signals are silently swallowed in several hot paths.

The two most dangerous gaps are (1) bare `except Exception` blocks that catch task cancellations without re-raising, and (2) the zero/None price path where `_get_price()` returns `0.0` on ticker fetch failure but callers in `executor.py::execute_trade()` and `risk/rules.py::check()` do not gate on `price > 0` before computing notional and order parameters. A zero price reaching the OKX MCP tool call would produce a malformed order.

The remaining requirements (SAFE-03 through SAFE-08) are straightforward defensive programming: snapshot isolation for the margin ratio, `asyncio.wait_for` wrapping the lock acquisition, a one-line regex/whitelist sanitiser before DB writes, `.get()` with defaults throughout `position_meta` access, and a minimum-notional check after the DA REDUCE_SIZE factor is applied.

**Primary recommendation:** Fix in dependency order — SAFE-01 first (exception handling), then SAFE-02 (price validation), then SAFE-04 (lock timeout), then SAFE-03 (snapshot), then SAFE-06/07/08. Each fix is a small, localised code change. None require new dependencies.

---

## Standard Stack

### Core (already installed in venv)

| Library | Version | Purpose | Why Standard |
|---------|---------|---------|--------------|
| Python stdlib `asyncio` | 3.12 | Cooperative concurrency, task cancellation | Already in use; `asyncio.wait_for` is the idiomatic lock-timeout primitive |
| Python stdlib `re` | 3.12 | LLM output sanitisation via regex | No new dep; sufficient for stripping SQL/script injection payloads from `reasoning` text |
| `pydantic` | ≥2.0 (installed) | Schema enforcement, field validation | Already used for `_LLMDecision`; extend validators for SAFE-02 price checks |
| `pytest` | 9.0.2 (venv) | Unit tests for all guards | Already in venv; existing tests in `tests/` follow same pattern |

### No New Dependencies Required

All SAFE-01 through SAFE-08 fixes use only Python standard library primitives and existing project libraries. No new packages need to be installed.

**Version verification:**
- `pytest` 9.0.2 confirmed in venv (`venv/bin/python -m pytest --version`)
- Python 3.12 confirmed from venv path (`venv/lib/python3.12/`)

---

## Architecture Patterns

### Recommended Project Structure (no changes)

All fixes land in existing files. No new modules.

```
agent/
├── analyzer.py        # SAFE-04: wrap lock acquisition with asyncio.wait_for
├── executor.py        # SAFE-02: price > 0 guard before order placement
├── position_monitor.py  # SAFE-07: .get() with defaults for all position_meta reads
├── synthesis.py       # SAFE-08: validate notional >= min_order_notional after DA factor
agent.py               # SAFE-01: re-raise CancelledError, SAFE-03: snapshot margin_ratio
analysis/
└── data_gatherer.py   # SAFE-02: validate price in _get_price() return path
db.py                  # SAFE-06: sanitise reasoning text before INSERT
risk/
└── rules.py           # SAFE-01: exception re-raise audit in _seed_pnl_from_db
config.py              # SAFE-05: verify credentials not cached in module globals
tests/
└── test_safety_hardening.py  # NEW: tests for all 8 requirements
```

### Pattern 1: CancelledError-Safe Exception Handler

**What:** Catch only the expected exceptions; always re-raise `BaseException` subclasses that are not `Exception`.
**When to use:** Every `except Exception` block that performs "absorb and continue" logic.

```python
# BEFORE (unsafe)
try:
    result = await some_coro()
except Exception as e:
    logger.error(f"Failed: {e}")

# AFTER (SAFE-01 compliant)
try:
    result = await some_coro()
except asyncio.CancelledError:
    raise           # always re-raise — cooperative cancellation must propagate
except Exception as e:
    logger.error(f"Failed: {e}")
```

**Key fact (HIGH confidence, official Python docs):** Since Python 3.8, `asyncio.CancelledError` is a direct subclass of `BaseException`, NOT `Exception`. A bare `except Exception` does NOT catch it in Python 3.8+. However, `except BaseException` DOES. The project must audit for any `except BaseException` or `except:` (bare) patterns in asyncio context that do not re-raise `CancelledError`.

The existing `except Exception` blocks in this codebase will NOT accidentally swallow `CancelledError` in Python 3.12 — but several blocks use `except Exception` to guard inner coroutines that themselves contain `asyncio.gather` or `asyncio.to_thread` calls. The risk is when a parent task is cancelled while one of those inner coroutines is awaited: the cancellation propagates as `CancelledError` into the inner coroutine's `.send()` path and can get re-wrapped as a plain exception if the inner code catches `BaseException` or uses a bare `except:`.

Files to audit for bare `except:` (not `except Exception`):
- `interfaces/telegram_bot.py` lines 155, 381, 463, 587, 609, 674, 798, 806
- `agent/executor.py` line 79
- `monitoring/watchdog.py` line 75
- `analysis/data_gatherer.py` — the `safe()` inner function catches `Exception` generically
- `utils.py` line 41

The `safe()` helper in `data_gatherer.py:69-74` wraps every MCP fetch in `except Exception` which is safe for fetch failures but could mask a `BaseException` from an inner `asyncio.to_thread` call being cancelled. Add explicit `CancelledError` re-raise inside `safe()`.

### Pattern 2: Price Guard Before Order Execution

**What:** Validate `current_price > 0` at the point of order submission, not downstream in the risk engine.
**When to use:** Immediately after `get_current_price()` returns.

```python
# executor.py::execute_trade() — add guard at entry
current_price = await get_current_price(inst_id, constellation, side)
if not current_price or current_price <= 0:
    logger.error(f"[{inst_id}] Price fetch returned {current_price} — aborting order")
    return -1   # caller treats -1 as failed execution

# data_gatherer.py::_get_price() — ensure None/0 returns are explicit
def _get_price(ticker: dict) -> float:
    bid = float(ticker.get("bid") or 0)
    ask = float(ticker.get("ask") or 0)
    if bid and ask:
        return (bid + ask) / 2.0
    last = float(ticker.get("last", 0) or 0)
    return last   # caller must check > 0; this function's contract is "may return 0"
```

**Note:** `_get_price()` already returns `0.0` on empty ticker. The gap is that `get_current_price()` in `executor.py:36-51` also returns `0.0` on any `Exception`. The `execute_trade()` caller never checks. Similarly, `run_analysis_cycle` calls `_get_current_price()` before passing to `risk.check()` at line 428 of `agent.py`, and `risk.check()` computes `(trade_value / portfolio_value)` without checking `current_price > 0`.

### Pattern 3: asyncio.wait_for for Lock Timeout

**What:** Wrap the lock acquisition in `asyncio.wait_for()` with a configurable timeout. Use a real `asyncio.Lock` instead of a plain set for proper cooperative semantics.
**When to use:** Any per-ticker lock that could be held indefinitely if a coroutine crashes.

```python
# Current pattern (no timeout):
if ticker in self._analysis_in_progress:
    return False
self._analysis_in_progress.add(ticker)

# SAFE-04 compliant pattern using Lock with timeout:
# In __init__:
self._ticker_locks: dict[str, asyncio.Lock] = {}

# Acquisition with timeout:
lock = self._ticker_locks.setdefault(ticker, asyncio.Lock())
try:
    await asyncio.wait_for(lock.acquire(), timeout=lock_timeout_seconds)
except asyncio.TimeoutError:
    logger.error(f"[{ticker}] Ticker lock timed out after {lock_timeout_seconds}s — skipping")
    return False   # or raise to bubble up
```

**Alternative — simpler flag-based approach with cycle counter:** Since the existing pattern uses a set (not a real Lock), the simplest SAFE-04 fix is to pair each flag entry with a monotonic timestamp and evict stale entries at the top of each cycle:

```python
# In acquire_ticker_lock:
self._analysis_in_progress[ticker] = time.monotonic()  # change set → dict

# In release / next cycle:
cutoff = time.monotonic() - self.config.risk.lock_timeout_seconds
stale = [t for t, ts in self._analysis_in_progress.items() if ts < cutoff]
for t in stale:
    logger.warning(f"[{t}] Stale lock evicted after {self.config.risk.lock_timeout_seconds}s")
    self._analysis_in_progress.pop(t, None)
```

This is preferred over `asyncio.Lock` because the current flow does not `await` inside the lock acquisition — it is a synchronous set operation. A real `asyncio.Lock` would require making the acquisition async, touching every call site.

### Pattern 4: Margin Ratio Snapshot Isolation (SAFE-03)

**What:** Read `_margin_ratio` once at cycle start into a local variable; never read the instance attribute again during that cycle.
**When to use:** Any cycle-level value that could be updated by a concurrent background task.

```python
# agent/agent.py::run_analysis_cycle — capture snapshot at cycle start
async def run_analysis_cycle(self, watchlist: list[str]):
    portfolio, margin_ratio_snapshot = await self._refresh_portfolio()  # already returned as pair
    self._margin_ratio = margin_ratio_snapshot   # update instance state for next cycle
    # SAFE-03: use margin_ratio_snapshot exclusively for all checks in this cycle
    if 0 < margin_ratio_snapshot < 1.20 and not self.risk.trading_halted:
        ...
```

The existing `agent/agent.py` already captures `portfolio, margin_ratio = await refresh_portfolio(...)` at line 258. The issue is that `self._margin_ratio` is then set and the check uses `getattr(self, "_margin_ratio", 0)` at line 98 — which reads the instance attribute rather than the local. This is a one-line fix: use the local `margin_ratio` variable instead of `self._margin_ratio` in the same function scope.

### Pattern 5: LLM Output Sanitisation (SAFE-06)

**What:** Strip or escape characters that could form SQL injection or script injection payloads from LLM-generated `reasoning` text before writing to the database.
**When to use:** Any `db.record_trade()` or `db.record_lesson()` call that includes LLM-generated text.

```python
import re

_INJECTION_PATTERN = re.compile(
    r"(--|;|DROP\s+TABLE|INSERT\s+INTO|<script|javascript:|union\s+select|exec\s*\()",
    re.IGNORECASE,
)

def sanitise_llm_text(text: str, max_length: int = 500) -> str:
    """
    Remove prompt injection payloads from LLM output before DB write.
    Strips SQL injection keywords, HTML/JS tags, and enforces max length.
    Not a security boundary — defence-in-depth against persisted injection.
    """
    if not text:
        return ""
    text = str(text).strip()[:max_length]
    text = _INJECTION_PATTERN.sub("[REDACTED]", text)
    return text
```

**Implementation location:** Add `sanitise_llm_text()` to `utils.py`. Call it in `db.record_trade()` on the `reasoning` field, and in `db.record_lesson()` on the `lesson` field.

**Scope note:** SQLite parameterised queries (already used throughout `db.py`) already prevent SQL injection at the driver level. SAFE-06 is a defence-in-depth measure against re-execution scenarios where stored LLM text is later rendered in a Telegram message, dashboard, or fed back into a prompt as "past context". The primary concern is the latter — `memory_vector.query_similar_analyses()` injects stored reasoning back into the LLM prompt each cycle.

### Pattern 6: position_meta Safe Access (SAFE-07)

**What:** Replace all `meta["key"]` subscript access with `meta.get("key", default)` and log on unexpected absence.
**When to use:** All reads of `position_meta` dict entries.

```python
# BEFORE (unsafe — raises KeyError if key missing)
opened_at = meta["opened_at"]

# AFTER (SAFE-07 compliant)
opened_at = meta.get("opened_at", 0)
if not opened_at:
    logger.warning(f"[{inst_id}] position_meta missing 'opened_at' — defaulting to 0")
```

**Audit result:** `position_monitor.py` uses `.get()` for most reads. However, `meta.get("opened_at", 0)` at line 85 is safe. Other fields accessed: `"tp_price"`, `"notional"`, `"sz_contracts"`, `"breakeven_done"` — all use `.get()`. The `agent.py` version of `_run_position_monitor` (the pre-refactor copy) has the same pattern. Net: position_monitor appears largely safe. The full audit should grep for `meta\[` (subscript on meta dict) across all files.

### Pattern 7: DA REDUCE_SIZE Minimum Notional Validation (SAFE-08)

**What:** After applying `size_reduction_factor`, check the resulting notional against `min_order_notional` before returning the proposal to the caller.
**When to use:** In `agent/synthesis.py::run_devils_advocate()` after setting `proposal.size_reduction_factor`.

```python
# synthesis.py::run_devils_advocate — after REDUCE_SIZE is set
elif "REDUCE_SIZE" in critique_upper:
    proposal.size_reduction_factor = 0.6
    # SAFE-08: eagerly check if the reduced notional is viable
    # (Kelly hasn't run yet, so we check against the proposal's current notional)
    if proposal.notional > 0:
        projected = proposal.notional * 0.6
        min_notional = config.trading.min_order_notional
        if projected < min_notional:
            logger.info(
                f"[{inst_id}] DA REDUCE_SIZE → notional ${projected:.2f} < min ${min_notional:.2f}"
                f" — upgrading to ABORT to avoid sub-minimum order"
            )
            proposal.action = "HOLD"
            proposal.size_reduction_factor = 1.0
            return proposal
```

**Important:** Kelly recomputes notional for BUY orders after DA runs (in `analyzer.py`). The `size_reduction_factor` is applied POST-Kelly at line 465-468 of `agent.py`. The minimum check must therefore happen after Kelly, not in synthesis. The correct fix is in `analyzer.py` after Kelly is applied:

```python
# analyzer.py — after DA factor applied to Kelly notional
if proposal.size_reduction_factor < 1.0:
    reduced = round(proposal.notional * proposal.size_reduction_factor, 2)
    if reduced < config.trading.min_order_notional:
        logger.warning(
            f"[{inst_id}] DA-reduced notional ${reduced:.2f} below OKX min"
            f" ${config.trading.min_order_notional:.2f} — HOLD"
        )
        proposal.action = "HOLD"
        return proposal
    proposal.notional = reduced
```

### Anti-Patterns to Avoid

- **Catching `BaseException` without re-raising `CancelledError`:** Will break cooperative cancellation on Python 3.12.
- **Checking price at the risk engine layer only:** The risk engine receives `current_price` as a parameter — if it is 0, division-by-zero is only one of several downstream failures.
- **Using `except Exception: pass` in any new code:** Any silent swallow is a regression against SAFE-01.
- **Calling `re.compile()` inside a hot loop for sanitisation:** Compile the regex once at module level.
- **Modifying `_position_meta` inside the loop that iterates over it:** Already guarded by key-snapshotting in `position_monitor.py`; don't break this pattern.

---

## Don't Hand-Roll

| Problem | Don't Build | Use Instead | Why |
|---------|-------------|-------------|-----|
| Lock with timeout | Custom coroutine that polls | `asyncio.wait_for(lock.acquire(), timeout=N)` | Stdlib primitive, handles cancellation correctly |
| SQL injection prevention | Custom SQL escaper | Parameterised queries (already used in `db.py`) + `re.sub()` for text content | Driver-level parameterisation is the correct defence |
| Text length enforcement | Custom truncation with iteration | `str(text)[:N]` | Already used in `_LLMDecision.strip_reasoning` |
| Async timeout | `asyncio.sleep()` polling loop | `asyncio.wait_for()` | Correct primitive, cancels the inner coroutine rather than polling |

**Key insight:** All eight requirements are satisfied by Python standard library primitives and defensive Python patterns. No new packages. The value is in applying them consistently, not in building sophisticated machinery.

---

## Common Pitfalls

### Pitfall 1: asyncio.CancelledError Inheritance in Python 3.8+

**What goes wrong:** Developer writes `except Exception as e: logger.error(...); return` inside an async function. Under Python 3.8+, `CancelledError` is a `BaseException` so this catch does NOT intercept it. The developer adds `except BaseException` to catch "everything" — and now task cancellation is swallowed.
**Why it happens:** Confusion between Python 3.7 (where `CancelledError` was an `Exception` subclass) and 3.8+.
**How to avoid:** Only add `except asyncio.CancelledError: raise` as an explicit re-raise when using `except BaseException`. Never use bare `except:` in new code.
**Warning signs:** Daemon hangs on Ctrl-C; `asyncio.Task.cancel()` calls seem to have no effect; APScheduler shutdown takes indefinitely.

### Pitfall 2: Zero-Price Passing Through to Risk Engine

**What goes wrong:** `_get_price()` returns `0.0` on ticker fetch failure. The `risk.check()` call computes `trade_value = proposal.notional` for the notional path (not `quantity * price`), so a zero price does not directly cause division by zero in check(). However, `kelly_notional()` receives `portfolio_value` (not price), and `execute_trade()` computes `sz_contracts = notional / (price * lot_size)` — a division-by-zero crash.
**Why it happens:** Price validation is assumed to happen somewhere else.
**How to avoid:** Validate at the point of use: immediately after `get_current_price()` returns, before passing to any math.
**Warning signs:** `ZeroDivisionError` in executor logs; orders with quantity `inf` or `nan` submitted to OKX.

### Pitfall 3: Lock Stale Entry Accumulation

**What goes wrong:** The current `_analysis_in_progress` set entries are cleaned up by `release_ticker_lock()` in a `finally` block. If the coroutine crashes before the `finally` runs (e.g., if the event loop itself is restarted), entries accumulate and the ticker is permanently locked out.
**Why it happens:** The `finally` guarantee only holds if the coroutine completes (normally or via exception) within the same event loop. A hard restart or `os.abort()` bypasses it.
**How to avoid:** Add cycle-start stale-entry eviction (timestamp-based as described in Pattern 3). The lock set is in-memory and cleared on process restart, so this is a cycle-level concern, not a cross-restart one.
**Warning signs:** After a cycle where an instrument analysis hung, subsequent cycles silently skip that instrument with "Analysis already in progress" even though no analysis is running.

### Pitfall 4: Sanitisation Breaking Valid Trade Reasoning

**What goes wrong:** The sanitisation regex catches benign phrases like "DROP in momentum" or "SELECT the right entry" and redacts them, making the `reasoning` field unreadable in the Telegram alert and logs.
**Why it happens:** Overly broad regex patterns.
**How to avoid:** Match word boundaries: `r"\bDROP\s+TABLE\b"` instead of `r"DROP\s+TABLE"`. Keep the regex targeted to actual injection patterns, not SQL keywords in general use.
**Warning signs:** `reasoning` fields show `[REDACTED]` in trade logs for obviously legitimate descriptions.

### Pitfall 5: position_meta None vs. Missing Key

**What goes wrong:** `self._position_meta.get(inst_id)` returns `None` when the key doesn't exist. Code then calls `meta.get("opened_at", 0)` which raises `AttributeError: 'NoneType' object has no attribute 'get'`.
**Why it happens:** The pattern `meta = position_meta.get(inst_id); meta.get("key", default)` requires the guard `if meta:` before the inner `.get()`.
**How to avoid:** Always check `if meta is not None:` or `if meta:` before any attribute access on the result.
**Warning signs:** `AttributeError` on `NoneType` in position monitor logs.

---

## Code Examples

### Exception Handler Upgrade (SAFE-01)

```python
# Source: Python 3.12 asyncio documentation — task cancellation semantics
# Pattern: safe inner-coroutine wrapper
async def safe(coro):
    try:
        return await coro
    except asyncio.CancelledError:
        raise                        # MUST propagate cancellation
    except Exception as e:
        logger.debug(f"Data fetch failed (non-fatal): {e}")
        return {}
```

### Price Guard (SAFE-02)

```python
# executor.py::execute_trade — add at entry point
if not current_price or current_price <= 0:
    logger.error(
        f"[{inst_id}] Skipping {proposal.action}: price={current_price} (zero/None) "
        f"— cannot compute order parameters safely"
    )
    return -1
```

### Stale Lock Eviction (SAFE-04)

```python
# risk/rules.py::RiskEngine — change _analysis_in_progress to dict
import time as _time

# In __init__:
self._analysis_in_progress: dict[str, float] = {}  # ticker → monotonic timestamp

def acquire_ticker_lock(self, ticker: str, timeout_seconds: float = 300.0) -> bool:
    now = _time.monotonic()
    # Evict stale entries first
    stale = [t for t, ts in self._analysis_in_progress.items()
             if now - ts > timeout_seconds]
    for t in stale:
        logger.warning(f"[{t}] Stale analysis lock evicted after {timeout_seconds}s")
        self._analysis_in_progress.pop(t, None)
    if ticker in self._analysis_in_progress:
        return False
    self._analysis_in_progress[ticker] = now
    return True

def release_ticker_lock(self, ticker: str):
    self._analysis_in_progress.pop(ticker, None)
```

### LLM Text Sanitisation (SAFE-06)

```python
# utils.py — add module-level
import re as _re
_INJECTION_RE = _re.compile(
    r"(?i)(--|;{2,}|DROP\s+TABLE|INSERT\s+INTO|<script[\s>]|javascript\s*:|"
    r"\bunion\s+select\b|exec\s*\(|xp_cmdshell)",
)

def sanitise_llm_text(text: str, max_length: int = 500) -> str:
    """Strip injection patterns from LLM output before DB persistence."""
    if not text:
        return ""
    text = str(text).strip()[:max_length]
    return _INJECTION_RE.sub("[FILTERED]", text)
```

### position_meta Safe Access (SAFE-07)

```python
# position_monitor.py — guard pattern for all meta reads
meta = position_meta.get(inst_id)
if meta is None:
    logger.warning(f"[{inst_id}] No position_meta entry — skipping advanced monitoring")
else:
    opened_at = meta.get("opened_at", 0)
    if not opened_at:
        logger.warning(f"[{inst_id}] position_meta['opened_at'] missing — defaulting to 0")
    tp_price  = meta.get("tp_price", 0)
    notional  = meta.get("notional", 0)
    sz_contracts = meta.get("sz_contracts", 0)
```

### DA REDUCE_SIZE Minimum Check (SAFE-08)

```python
# analyzer.py — after DA factor is applied, before returning proposal
if getattr(proposal, "size_reduction_factor", 1.0) < 1.0:
    reduced = round(proposal.notional * proposal.size_reduction_factor, 2)
    min_notional = config.trading.min_order_notional
    if reduced < min_notional:
        logger.warning(
            f"[{inst_id}] DA REDUCE_SIZE: ${proposal.notional:.2f} × "
            f"{proposal.size_reduction_factor} = ${reduced:.2f} < min ${min_notional:.2f} "
            f"— converting to HOLD"
        )
        proposal.action = "HOLD"
        return proposal
    proposal.notional = reduced
    logger.info(f"[{inst_id}] DA REDUCE_SIZE applied | ${proposal.notional:.2f} → ${reduced:.2f}")
```

---

## State of the Art

| Old Approach | Current Approach | When Changed | Impact |
|--------------|------------------|--------------|--------|
| `asyncio.CancelledError` subclassed `Exception` | Subclasses `BaseException` | Python 3.8 | `except Exception` no longer catches it — this is the correct behaviour |
| Parameterised SQL as the only injection defence | Parameterised SQL + content sanitisation for re-use paths | Ongoing | Defence-in-depth needed when LLM text is re-injected into prompts |
| Manual asyncio timeout loops | `asyncio.wait_for(coro, timeout=N)` | Python 3.4+ | Stdlib primitive; handles cancellation correctly |

**Deprecated/outdated:**
- Python 3.7 behaviour where `CancelledError` was an `Exception` subclass: any code that relied on `except Exception` to intercept cancellation should be audited.

---

## Open Questions

1. **SAFE-05: Are credentials cached in the MCP server's env block at daemon startup?**
   - What we know: `config.py::_resolve_env_refs()` reads from `os.getenv()` at `Config` load time (once at startup). The resolved values are then embedded in `MCPServerConfig.env` dict, which is passed to the MCP subprocess as environment variables.
   - What's unclear: Whether the MCP subprocess re-reads from the OS environment at each tool call, or caches the values it received at launch. If the MCP subprocess is long-lived (it is — it's started once), the credential exposure window is the subprocess lifetime, not each call.
   - Recommendation: SAFE-05 is satisfied if credentials come from environment variables (not plaintext YAML). The current `config.py` already does this with a fallback warning. The planner should add a verification step: confirm `config.yaml` in the repo does NOT contain actual credential values (only `{apis.okx.api_key}` placeholders). Add a test that asserts no `OKX_` credential values appear in the parsed Config object when env vars are not set.

2. **Lock timeout value: what is the right default?**
   - What we know: The analysis cycle is 15 minutes. A ticker analysis that runs longer than 15 minutes is definitively hung.
   - What's unclear: Whether a 5-minute timeout (one-third of the cycle) is too aggressive for slow LLM calls on a loaded machine.
   - Recommendation: Default `lock_timeout_seconds = 300` (5 minutes). Make it configurable via `RiskConfig` so the operator can tune. The planner should add this field to `RiskConfig`.

3. **SAFE-06: Should sanitisation happen in utils.py or in db.py?**
   - What we know: Two call paths write LLM text: `db.record_trade(reasoning=...)` and `db.record_lesson(lesson=...)`.
   - What's unclear: Whether centralising sanitisation in `db.py` is cleaner (one place) vs. doing it at the caller (explicit).
   - Recommendation: Add `sanitise_llm_text()` to `utils.py` and call it in `db.record_trade()` and `db.record_lesson()`. This keeps `db.py` as the last line of defence, consistent with the existing pattern where `db.py` is the authoritative write layer.

---

## Environment Availability

| Dependency | Required By | Available | Version | Fallback |
|------------|-------------|-----------|---------|----------|
| Python 3.12 | All stdlib patterns | Yes | 3.12 (from venv path) | — |
| pytest | Tests for all requirements | Yes (venv) | 9.0.2 | — |
| No new packages needed | All requirements | N/A | N/A | — |

**Missing dependencies with no fallback:** None.

---

## Validation Architecture

### Test Framework

| Property | Value |
|----------|-------|
| Framework | pytest 9.0.2 |
| Config file | None — run from project root with venv |
| Quick run command | `venv/bin/python -m pytest tests/test_safety_hardening.py -x -q` |
| Full suite command | `venv/bin/python -m pytest tests/ -q` |

### Phase Requirements to Test Map

| Req ID | Behavior | Test Type | Automated Command | File Exists? |
|--------|----------|-----------|-------------------|-------------|
| SAFE-01 | `except Exception` does not swallow `asyncio.CancelledError` | unit | `venv/bin/python -m pytest tests/test_safety_hardening.py::test_cancelled_error_propagates -x` | No — Wave 0 |
| SAFE-01 | Bare `except:` does not appear in asyncio hot paths | static / unit | `venv/bin/python -m pytest tests/test_safety_hardening.py::test_no_bare_except_in_async_paths -x` | No — Wave 0 |
| SAFE-02 | Zero price causes cycle to log error and skip instrument | unit | `venv/bin/python -m pytest tests/test_safety_hardening.py::test_zero_price_skips_execution -x` | No — Wave 0 |
| SAFE-02 | None price causes cycle to log error and skip instrument | unit | `venv/bin/python -m pytest tests/test_safety_hardening.py::test_none_price_skips_execution -x` | No — Wave 0 |
| SAFE-03 | Margin ratio read at cycle start is not re-read during cycle | unit | `venv/bin/python -m pytest tests/test_safety_hardening.py::test_margin_ratio_snapshot_isolated -x` | No — Wave 0 |
| SAFE-04 | Stale lock entry evicted after timeout_seconds | unit | `venv/bin/python -m pytest tests/test_safety_hardening.py::test_stale_lock_evicted -x` | No — Wave 0 |
| SAFE-04 | Lock released after analysis completes | unit (existing covers partially) | `venv/bin/python -m pytest tests/test_agent_fixes.py -x` | Yes |
| SAFE-05 | No credential values appear in Config when env vars absent | unit | `venv/bin/python -m pytest tests/test_safety_hardening.py::test_credentials_not_in_config_without_env -x` | No — Wave 0 |
| SAFE-06 | SQL injection pattern in LLM reasoning is filtered before DB write | unit | `venv/bin/python -m pytest tests/test_safety_hardening.py::test_sql_injection_filtered -x` | No — Wave 0 |
| SAFE-06 | Script injection in reasoning is filtered before DB write | unit | `venv/bin/python -m pytest tests/test_safety_hardening.py::test_script_injection_filtered -x` | No — Wave 0 |
| SAFE-07 | Missing `opened_at` in position_meta logs warning and uses default 0 | unit | `venv/bin/python -m pytest tests/test_safety_hardening.py::test_missing_opened_at_uses_default -x` | No — Wave 0 |
| SAFE-07 | Missing `tp_price` in position_meta does not raise KeyError | unit | `venv/bin/python -m pytest tests/test_safety_hardening.py::test_missing_tp_price_no_keyerror -x` | No — Wave 0 |
| SAFE-08 | DA REDUCE_SIZE resulting in sub-minimum notional → HOLD, not sub-minimum order | unit | `venv/bin/python -m pytest tests/test_safety_hardening.py::test_da_reduce_size_min_notional_guard -x` | No — Wave 0 |

### Sampling Rate

- **Per task commit:** `venv/bin/python -m pytest tests/test_safety_hardening.py -x -q`
- **Per wave merge:** `venv/bin/python -m pytest tests/ -q`
- **Phase gate:** Full suite green before `/gsd:verify-work`

### Wave 0 Gaps

- [ ] `tests/test_safety_hardening.py` — covers SAFE-01 through SAFE-08 (12 new tests)
- [ ] No conftest.py needed — mocking via `unittest.mock` following existing test patterns

---

## Sources

### Primary (HIGH confidence)

- Python 3.12 asyncio documentation — `asyncio.CancelledError` inherits from `BaseException` (PEP 607, Python 3.8+)
- Python 3.12 stdlib documentation — `asyncio.wait_for()` timeout semantics
- Direct codebase audit — all 8 requirements traced to specific files and line numbers

### Secondary (MEDIUM confidence)

- Python asyncio best practices (official docs) — cooperative cancellation patterns
- SQLite parameterised query documentation — driver-level injection prevention

### Tertiary (LOW confidence)

- None — all claims are either directly observed in source code or verified in official Python docs.

---

## Metadata

**Confidence breakdown:**

- Standard stack: HIGH — no new dependencies; all stdlib
- Architecture: HIGH — code locations verified by direct file reading
- Pitfalls: HIGH — derived from direct codebase analysis, not general knowledge

**Research date:** 2026-03-25
**Valid until:** 2026-06-25 (stable Python stdlib; no fast-moving external dependencies)
