# Technology Stack

**Project:** Cynosure — Hardening and Feature Upgrade Milestone
**Researched:** 2026-03-25
**Scope:** Additions only. OKX, Ollama, pandas, numpy, FastAPI, APScheduler, and the existing TA stack are not re-researched here.

---

## Additions to Existing Stack

This milestone adds five capability areas to a live Python 3.12 async daemon. Every library below is a net-new addition to `requirements.txt`.

---

### Capability 1: Error Handling Hardening

**Goal:** Replace bare `except Exception` blocks with structured error propagation. Provide retry logic for transient failures (price fetch, OKX API calls). Prevent silent swallowing of exceptions on the critical trading path.

#### Core: Standard Library — No New Package

| Technology | Version | Purpose | Why |
|------------|---------|---------|-----|
| `asyncio.TaskGroup` | stdlib (Python 3.11+, available in 3.12) | Structured concurrency — cancel sibling tasks on failure | Replaces `asyncio.gather(return_exceptions=True)` anti-pattern. When one task in a `TaskGroup` fails, all siblings are cancelled and the exception propagates. Prevents "orphaned task" hangs. |
| `ExceptionGroup` / `except*` | stdlib (Python 3.11+) | Aggregate multiple concurrent failures into one raise | Pairs with `TaskGroup`. Use `except* PriceFetchError` to handle specific exception subtypes from concurrent gather calls. Eliminates information loss from bare except. |
| Custom exception hierarchy | stdlib | Domain-specific exception types (e.g. `PriceFetchError`, `LLMValidationError`, `OrderRejectedError`) | Typed exceptions allow callers to distinguish recoverable from fatal errors. Without types, every caller must inspect the message string — a maintenance trap. |

**Confidence:** HIGH — stdlib, fully documented in Python 3.12 docs.

#### Retry: `tenacity`

| Technology | Version | Purpose | Why |
|------------|---------|---------|-----|
| `tenacity` | 9.1.4 (released 2026-02-07) | Decorator-based retry with exponential backoff for async functions | OKX API calls, price fetches, and Ollama inference all have transient failure modes. Tenacity's `@retry` decorator handles exponential backoff, jitter, and stop conditions without boilerplate. Fully supports `asyncio` via `AsyncRetrying`. |

```bash
pip install tenacity==9.1.4
```

**Why not `backoff`?** Tenacity is more actively maintained and has richer async support (native `AsyncRetrying` class, not just a decorator wrapper).

**Why not `stamina`?** Stamina is a thin tenacity wrapper with Sentry/structlog integration — worth knowing about, but adds an opaque layer. Use tenacity directly for full control.

**Confidence:** HIGH — confirmed via PyPI release data, official docs.

---

### Capability 2: Strict LLM Structured Output Validation

**Goal:** Enforce full Pydantic schema against every Ollama response. Reject incomplete/malformed responses with a typed `LLMValidationError`. Never silently fill default values on missing fields. Retry with corrective prompt on failure.

#### Pydantic v2 (already installed — upgrade path)

| Technology | Version | Purpose | Why |
|------------|---------|---------|-----|
| `pydantic` | 2.12.x (stable, Oct 2025) | Schema definition + validation + serialization of LLM outputs | Already in requirements.txt. Use `model_validate_json()` with `strict=True` to reject partial responses. Use `model_json_schema()` to generate the `format=` schema for Ollama. This eliminates the GBNF-grammar-only approach (grammar forces structure but does not validate semantic correctness). |

**How it integrates with existing GBNF approach:** GBNF grammar (already used) forces syntactic JSON. Pydantic `model_validate_json(strict=True)` adds semantic validation — required fields present, correct types, no extra keys. These are complementary layers. Keep GBNF; add Pydantic on top.

**The `strict=True` flag matters.** Without it, Pydantic will coerce `"1.5"` to `float` silently. With `strict=True` (or `model_config = ConfigDict(strict=True)`), type mismatches raise `ValidationError` instead of silently succeeding.

**Confidence:** HIGH — Pydantic v2 docs, confirmed stable release.

#### Instructor (optional enhancement, recommended for retry logic)

| Technology | Version | Purpose | Why |
|------------|---------|---------|-----|
| `instructor` | 1.14.5 (released 2026-01-29) | Wraps Ollama client with Pydantic validation + automatic retry-with-correction | When Ollama returns a response that fails Pydantic validation, Instructor re-prompts with the validation error appended to the context. Supports Ollama natively via `instructor.from_provider("ollama/...")`. Has async client support. 3M+ monthly downloads. |

```bash
pip install instructor==1.14.5
```

**Why not raw Pydantic + tenacity alone?** Raw Pydantic + tenacity retries blindly — it re-asks the same prompt and gets the same bad output. Instructor feeds the validation error back to the model as context, which fixes the structural problem. For a system where LLM validation failures have caused undetected bad trades, this is the safer design.

**Why not `ollama-instructor` (1.1.0)?** Smaller project, lower adoption, less actively maintained than `instructor`. Instructor has the Ollama integration as a first-class supported path.

**What NOT to use:** `pydantic-ai` — this is Pydantic's own agent framework. It adds a full agent abstraction layer over the LLM. Cynosure already has its own agent orchestration; wrapping it in another framework would create an abstraction conflict and limit direct control over the synthesis pipeline.

**Confidence:** HIGH (Pydantic), MEDIUM (Instructor — confirmed via PyPI and official docs, Ollama integration documented at python.useinstructor.com).

---

### Capability 3: Anomaly Alerting System

**Goal:** Detect and route system health events (exception storms, price fetch failures, lock timeouts, margin warnings, consecutive LLM failures) to Telegram. Provide structured logs that persist anomaly context for post-mortem analysis. The existing Telegram bot is already wired; this is about structured logging and anomaly detection hooks feeding into it.

#### Structured Logging: `structlog`

| Technology | Version | Purpose | Why |
|------------|---------|---------|-----|
| `structlog` | 25.5.0 (released 2025-10-27) | Structured, async-native logging with bound context | Standard Python `logging` is line-oriented text. structlog emits machine-readable key-value pairs. In async code, `structlog.contextvars` binds context (cycle ID, symbol, task type) to all log entries within a coroutine without passing loggers manually. Has async methods (`ainfo`, `aerror`) that off-load formatting to a thread pool — no event-loop blocking. |

```bash
pip install structlog==25.5.0
```

**Why not standard `logging`?** `logging` is synchronous by default and requires careful configuration to avoid blocking the event loop. structlog wraps stdlib logging as its backend while adding async methods, bound context, and JSON output. It's additive, not a replacement.

**Why not `loguru`?** Loguru is excellent for scripts but lacks the async context variable binding that a long-running async daemon needs. structlog's `contextvars` integration is the right tool for tracking which analysis cycle, symbol, and task generated each log line.

**Confidence:** HIGH — official structlog docs confirmed version, async patterns documented.

#### Exception Tracking: `sentry-sdk`

| Technology | Version | Purpose | Why |
|------------|---------|---------|-----|
| `sentry-sdk` | 2.55.x (current stable, Feb 2026) | Captures unhandled exceptions, groups by fingerprint, counts frequency, provides occurrence timelines | Sentry's Python SDK has first-class `AsyncioIntegration` that instruments the event loop. Add `AsyncioIntegration()` and initialize inside the first async function. Self-hosted Sentry (via Docker) requires no external service. For a live trading system, Sentry's "exception storm" detection (alert when N occurrences in T seconds) maps exactly to the anomaly alerting requirement. |

```bash
pip install "sentry-sdk[asyncio]"
```

**Sentry vs. Telegram-only alerting:** Telegram is the notification channel. Sentry is the aggregation layer — it deduplicates, groups, and counts exceptions before deciding whether to alert. Without Sentry (or equivalent), every bare-except fix that now raises will generate a Telegram flood. Sentry sits between the exception and the alert.

**Self-hosted option:** `docker run --rm -it sentry/sentry`. The DSN points to localhost. No external service dependency in production.

**Why not `rollbar` or `bugsnag`?** Both require external cloud services. Sentry is the only major provider with a mature self-hosted path.

**Confidence:** HIGH — Sentry docs confirmed AsyncioIntegration, PyPI version confirmed.

#### Anomaly Detection: Custom Health Monitor (no new library)

The anomaly alerting requirements (exception storms, lock timeouts, consecutive LLM failures, margin warnings) are counters and rate checks — not ML anomaly detection. Implement as a lightweight `HealthMonitor` class using:
- `collections.Counter` for rolling window counts
- `asyncio.Lock` with `asyncio.wait_for()` for lock timeout detection
- Existing Telegram bot for delivery

No additional library needed. The complexity lives in the integration, not the detection algorithm.

**Confidence:** HIGH — this is a design recommendation, not a library choice.

---

### Capability 4: Backtesting Framework

**Goal:** Strategy replay (full pipeline P&L, win rate, drawdown) + per-signal validation (predictive power of individual indicators). Must work with historical OHLCV data already collected in SQLite. Must run the full signal pipeline — not a simplified replay.

#### Core Framework: `vectorbt` (open source)

| Technology | Version | Purpose | Why |
|------------|---------|---------|-----|
| `vectorbt` | 0.28.4 (released 2025-01-30) | Vectorized backtesting — portfolio stats, drawdown, Sharpe, win rate | vectorbt operates on pandas/numpy arrays with Numba acceleration. It can compute full portfolio-level statistics (max drawdown, Sharpe, win rate, CAGR) across thousands of parameter combinations in seconds. Supports crypto futures: maker/taker fees, funding rates. **Critically:** vectorbt is used as a statistics engine fed by Cynosure's own signal pipeline output — not as a strategy executor. |

```bash
pip install vectorbt==0.28.4
```

**Architecture pattern for this project:** Cynosure's full signal pipeline runs on historical bars → outputs signals as a time-series → vectorbt consumes the signal series and simulates portfolio evolution. This avoids reimplementing Cynosure's logic inside a backtesting framework and ensures the backtest exercises the real code.

**Why not vectorbt PRO ($20/month)?** The open-source version is sufficient for offline research. PRO adds parallelization and enhanced docs — valuable but not required for the milestone's goals.

**Why not `backtrader`?** Backtrader is event-driven and requires wrapping strategy logic as a `Strategy` class. Porting Cynosure's pipeline into Backtrader's interface would be a significant rewrite. vectorbt accepts pandas Series directly, which fits the "feed pipeline output into statistics engine" pattern.

**Why not `nautilus_trader`?** NautilusTrader is a full trading platform (Rust core, production-grade, nanosecond resolution). Its complexity is disproportionate to the goal. The backtesting setup overhead is high, and it's designed for teams building production trading infrastructure from scratch. Cynosure already has its own execution layer.

**Why not `backtesting.py`?** Single-asset only. Does not support portfolio-level analysis or crypto futures fee models.

**Why not `zipline-reloaded`?** Equity-focused. Python-slow event-driven engine. Poor crypto futures support.

**Confidence:** MEDIUM-HIGH — vectorbt confirmed active on PyPI (2025), crypto futures support confirmed, pattern of feeding external signals into vectorbt is documented.

#### Per-Signal Validation: `scipy.stats` (already available via numpy, or explicit install)

| Technology | Version | Purpose | Why |
|------------|---------|---------|-----|
| `scipy` | latest stable | Point-biserial correlation, t-tests, Mann-Whitney U for indicator predictive power | Per-signal validation asks: "Does EMA crossover predict the next bar's direction?" This is a hypothesis test. `scipy.stats.pointbiserialr` (binary outcome vs continuous indicator) and `scipy.stats.mannwhitneyu` (distribution comparison) are the standard statistical tools. No ML needed — clean statistical tests with interpretable results. |

```bash
pip install scipy
```

**Confidence:** HIGH — scipy is the standard Python scientific computing library, stdlib-adjacent.

---

### Capability 5: Position Metadata Safety Guards

**Goal:** Eliminate `KeyError` crashes on `position_meta[key]` access. Validate all position metadata fields before use. Provide typed access with clear failure semantics.

#### Tool: Pydantic v2 `BaseModel` (already installed)

No new library needed. The correct fix is to migrate position metadata from raw `dict` to a Pydantic `BaseModel`.

**Pattern:**

```python
from pydantic import BaseModel, Field
from typing import Optional

class PositionMeta(BaseModel):
    entry_price: float
    stop_loss: float
    take_profit: float
    trailing_stop_active: bool = False
    breakeven_migrated: bool = False
    last_checked: Optional[float] = None  # unix timestamp

    model_config = ConfigDict(extra="forbid")  # reject unknown keys
```

`extra="forbid"` causes `ValidationError` on unexpected keys (surfaces bugs). Optional fields with explicit defaults replace `dict.get(key, default)` patterns. `model_validate(raw_dict)` at position creation/load validates the incoming data once at the boundary.

**Why Pydantic over `TypedDict`?** TypedDict provides static type hints but no runtime validation. `position_meta["stop_loss"]` on a TypedDict raises `KeyError` the same as a raw dict. Pydantic's `model_validate()` validates at construction — the object is guaranteed correct or it raises before any trading logic runs.

**Why Pydantic over `dataclasses`?** Pydantic validates on construction and supports JSON round-trip natively (important for SQLite serialization/deserialization of position state). `dataclasses` validate nothing at runtime without custom `__post_init__`.

**Confidence:** HIGH — Pydantic v2 docs, confirmed pattern.

---

## Full New Dependencies Summary

| Library | Version | Pip Install | Capability Area | Already in requirements.txt |
|---------|---------|-------------|-----------------|------------------------------|
| `tenacity` | 9.1.4 | `tenacity==9.1.4` | Error handling / retry | No |
| `instructor` | 1.14.5 | `instructor==1.14.5` | LLM output validation | No |
| `structlog` | 25.5.0 | `structlog==25.5.0` | Anomaly alerting / logging | No |
| `sentry-sdk[asyncio]` | 2.55.x | `sentry-sdk[asyncio]` | Anomaly tracking | No |
| `vectorbt` | 0.28.4 | `vectorbt==0.28.4` | Backtesting | No |
| `scipy` | latest | `scipy` | Per-signal statistics | No |
| `pydantic` | 2.12.x | already installed | LLM validation + position metadata | Yes (upgrade) |

**No version pinned for `sentry-sdk`** — use `sentry-sdk[asyncio]` unpinned to stay on the security patch track. The `[asyncio]` extra pulls the `AsyncioIntegration` dependency.

---

## Installation

```bash
# Error handling
pip install tenacity==9.1.4

# LLM structured output
pip install instructor==1.14.5

# Anomaly alerting
pip install structlog==25.5.0 "sentry-sdk[asyncio]"

# Backtesting
pip install vectorbt==0.28.4 scipy
```

---

## Alternatives Considered

| Category | Recommended | Alternative | Why Not |
|----------|-------------|-------------|---------|
| LLM validation | instructor + pydantic v2 | pydantic-ai | Adds full agent framework layer; conflicts with Cynosure's own orchestration |
| LLM validation | instructor | ollama-instructor 1.1.0 | Smaller project, lower maintenance velocity, instructor has broader adoption |
| Retry logic | tenacity | stamina | Stamina is a thin tenacity wrapper — use the underlying library directly |
| Structured logging | structlog | loguru | Loguru lacks asyncio context variable binding for per-coroutine context tracking |
| Exception tracking | sentry-sdk | Telegram-only | No aggregation/deduplication layer; every raised exception becomes a Telegram message flood |
| Exception tracking | sentry-sdk self-hosted | Sentry cloud | Avoids external service dependency for a live financial system |
| Backtesting | vectorbt | backtrader | Requires porting strategy logic into Backtrader's Strategy class interface |
| Backtesting | vectorbt | nautilus_trader | Production-grade full platform; complexity far exceeds the research/validation goal |
| Backtesting | vectorbt | backtesting.py | Single-asset only; no portfolio-level stats; no crypto futures fee model |
| Backtesting | vectorbt | zipline-reloaded | Equity-focused; slow event-driven loop; poor crypto futures support |
| Position metadata | Pydantic BaseModel | TypedDict | TypedDict: no runtime validation; KeyError still possible |
| Position metadata | Pydantic BaseModel | dataclasses | dataclasses: no validation at construction without custom __post_init__ |
| Error structuring | Custom exception hierarchy | exceptions-only raise | Without typed exceptions, callers cannot distinguish recoverable from fatal errors |

---

## Integration Notes

### Pydantic + GBNF (LLM validation)
The existing GBNF grammar (Ollama `format` parameter) and Pydantic `model_validate_json(strict=True)` are complementary layers:
- GBNF: enforces syntactic JSON structure at token generation time
- Pydantic: enforces semantic correctness (all required fields, correct types) after generation

Both must pass. GBNF failure = garbage output. Pydantic failure = structurally valid but semantically wrong (e.g. `action: null`, missing `confidence`).

### structlog + Sentry
Wire Sentry's `SentryProcessor` into the structlog processor chain. Sentry receives structured events with all bound context keys (cycle ID, symbol, task). This gives Sentry rich context for grouping and deduplication — not just a bare exception message.

### vectorbt + Cynosure Pipeline
Do not reimport Cynosure's agent logic into vectorbt. Instead:
1. Run Cynosure's signal pipeline on historical OHLCV bars → emit `(timestamp, signal, direction, confidence)` records
2. Feed the signal series into vectorbt's `Portfolio.from_signals()` or `Portfolio.from_orders()`
3. vectorbt computes P&L, drawdown, win rate, Sharpe — without touching trade execution logic

This keeps backtesting as validation of the existing pipeline, not a parallel reimplementation.

---

## Confidence Assessment

| Area | Confidence | Basis |
|------|------------|-------|
| Error handling patterns (stdlib) | HIGH | Python 3.12 official docs, PEP 654 |
| tenacity async retry | HIGH | PyPI confirmed 9.1.4, official docs |
| Pydantic v2 strict validation | HIGH | Pydantic v2.12 official docs, confirmed release |
| instructor Ollama integration | MEDIUM | PyPI confirmed 1.14.5, Instructor docs confirm Ollama path; async pattern confirmed from docs |
| structlog async | HIGH | structlog 25.5.0 official docs |
| sentry-sdk asyncio | HIGH | Official Sentry docs for AsyncioIntegration |
| vectorbt for crypto | MEDIUM | PyPI confirmed 0.28.4, crypto futures fee support confirmed via community docs; architecture pattern (feed external signals) is inferred, not from official docs |
| scipy for signal statistics | HIGH | Standard scientific computing library, no uncertainty |
| Pydantic BaseModel for position metadata | HIGH | Pydantic v2 official docs |

---

## Sources

- Pydantic v2.12 release: https://pydantic.dev/articles/pydantic-v2-12-release
- Ollama structured outputs: https://docs.ollama.com/capabilities/structured-outputs
- Instructor library (PyPI): https://pypi.org/project/instructor/
- Instructor Ollama integration: https://python.useinstructor.com/integrations/ollama/
- tenacity (PyPI): https://pypi.org/project/tenacity/
- structlog 25.5.0 docs: https://www.structlog.org/en/stable/
- structlog async: https://www.structlog.org/en/stable/logging-best-practices.html
- sentry-sdk asyncio: https://docs.sentry.io/platforms/python/integrations/asyncio/
- vectorbt getting started: https://vectorbt.dev/
- vectorbt 0.28.4 (PyPI): https://pypi.org/project/vectorbt/
- Python 3.11 TaskGroup + ExceptionGroup: https://realpython.com/python311-exception-groups/
- PEP 654 Exception Groups: https://peps.python.org/pep-0654/
- backtesting framework comparison: https://autotradelab.com/blog/backtrader-vs-nautilusttrader-vs-vectorbt-vs-zipline-reloaded
