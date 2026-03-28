# Cynosure

## What This Is

Cynosure is a live algorithmic trading system for OKX perpetual futures. It runs a scheduled analysis cycle every 15 minutes: gathering market data across multiple timeframes, running a deterministic signal pipeline (EMA/RSI/MACD/OFI/VWAP/TimesFM), synthesizing a trade decision via a local LLM (Ollama/Qwen), passing it through a risk engine (Kelly sizing, loss limits, circuit breakers), and executing OCO orders on OKX. It is currently deployed and trading real capital.

## Core Value

Every trade decision must be safe to execute — silent failures, unvalidated LLM outputs, and unhandled errors cannot be allowed to reach the exchange while real money is at risk.

## Requirements

### Validated

- ✓ Cycle-based analysis every 15 minutes (APScheduler) — existing
- ✓ Multi-timeframe technical signal pipeline (EMA/RSI/MACD/OFI/VWAP, 15m/1H/4H) — existing
- ✓ TimesFM neural price forecasting (1H→4H, 4H→24H) — existing
- ✓ L2 orderbook imbalance and whale wall detection — existing
- ✓ LLM synthesis (Ollama, Qwen3.5, single-pass JSON decision) — existing
- ✓ Ensemble check + Devil's Advocate challenge pass — existing
- ✓ Risk engine: Kelly Criterion sizing, EV gate, correlation check — existing
- ✓ Risk circuit breakers: daily loss limit, max positions, consecutive-loss halt — existing
- ✓ OCO order execution (market entry + algo SL + algo TP) on OKX — existing
- ✓ Position lifecycle management (trailing stop, breakeven migration, stale exit) — existing
- ✓ SQLite trade ledger + Qdrant vector semantic memory — existing
- ✓ Telegram bot interface (alerts, /state, /resume, /pause commands) — existing
- ✓ Hot-reload config (ConfigWatcher on config.yaml) — existing
- ✓ Daily review: outcome sync, lessons generation, counter reset — existing
- ✓ MCP-based OKX exchange integration with prompt injection defense — existing
- ✓ FastAPI dashboard — existing

### Active

**Safety Track (fix silent failures, running parallel to features):**
- [ ] Replace bare `except Exception` handlers throughout — log + re-raise or handle specifically
- [ ] Validate price before use — reject zero/None prices, alert on stale price
- [ ] Fix portfolio refresh race condition — snapshot margin ratio atomically before cycle proceeds
- [ ] Add timeout to ticker analysis lock — no permanent hangs on analysis crash
- [ ] Move OKX credentials out of module globals — load from env at use-time only
- [ ] Sanitize LLM output before DB storage — prevent prompt injection persistence
- [ ] Validate position metadata field existence before access — guard all `position_meta[key]` reads
- [ ] Validate devil's advocate notional reduction against exchange minimum order size

**Features Track (new capabilities, running parallel to safety fixes):**
- [ ] Strict LLM structured output validation — enforce full Pydantic schema, reject incomplete responses, never silently fill defaults
- [ ] Anomaly alerting via Telegram — system health events: exception storms, price fetch failures, lock timeouts, margin warnings, consecutive LLM failures
- [ ] Backtesting framework — strategy replay (full pipeline P&L, win rate, drawdown) + per-signal validation (predictive power of individual indicators)
- [ ] Improved signal pipeline — additional indicators or regime detection improvements (specifics TBD during planning)

### Out of Scope

- Multi-exchange support — OKX only for now; adding exchanges would require significant exchange abstraction
- Web UI rewrite — FastAPI dashboard exists; no full UI overhaul in this milestone
- Cloud LLM (non-local) as primary — Ollama stays primary; cloud fallback is a future milestone concern
- Automated fine-tuning / LoRA training — unsloth infrastructure exists but training workflow is out of scope
- High-frequency trading (<15min cycles) — APScheduler at 15min granularity is deliberate

## Context

- **Live system:** Real capital at risk. Safety changes must not break execution paths. Prefer additive fixes (guards, validation) over refactors during safety track.
- **Codebase state:** Recently refactored into `agent/` package split (agent.py, synthesis.py, executor.py, position_monitor.py). Clean separation of concerns. Refactor commits are recent (last 4 commits).
- **LLM constraints:** Local inference only (Ollama). Grammar-constrained decoding (GBNF) already in use for JSON forcing. Structured output improvements should work within this constraint.
- **No test suite:** Zero automated tests. Backtest framework will be the first systematic validation tooling.
- **Known fragile areas:** Candle parsing, TimesFM serialized inference (blocks gather()), vector embedding on hot path (~100ms), bare exception handlers throughout.

## Constraints

- **Runtime:** Python 3.12, asyncio, no compilation step — all changes must be pure Python compatible
- **Exchange:** OKX only, via MCP stdio transport — no direct REST calls bypassing constellation
- **LLM:** Local Ollama — no changes that require internet connectivity for inference
- **Live system stability:** Safety track changes must be testable without disrupting running daemon; prefer feature flags or safe defaults
- **No breaking config changes:** `config.yaml` schema changes must be backward-compatible or provide migration path

## Key Decisions

| Decision | Rationale | Outcome |
|----------|-----------|---------|
| Parallel safety + features tracks | System is live; features can't wait on safety, safety can't wait on features | — Pending |
| Safety fixes are additive (guards, not refactors) | Minimizes regression risk on live system | — Pending |
| Structured output: enforce strictly, never silent defaults | Silent defaults have caused undetected bad trades | — Pending |
| Backtest uses full signal pipeline (not simplified replay) | Simplified replay wouldn't catch real synthesis bugs | — Pending |

---

## Evolution

This document evolves at phase transitions and milestone boundaries.

**After each phase transition** (via `/gsd:transition`):
1. Requirements invalidated? → Move to Out of Scope with reason
2. Requirements validated? → Move to Validated with phase reference
3. New requirements emerged? → Add to Active
4. Decisions to log? → Add to Key Decisions
5. "What This Is" still accurate? → Update if drifted

**After each milestone** (via `/gsd:complete-milestone`):
1. Full review of all sections
2. Core Value check — still the right priority?
3. Audit Out of Scope — reasons still valid?
4. Update Context with current state

---
*Last updated: 2026-03-25 after initialization*
