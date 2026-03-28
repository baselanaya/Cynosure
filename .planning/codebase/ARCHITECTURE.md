# Architecture

**Analysis Date:** 2026-03-25

## Pattern Overview

**Overall:** Event-driven quantitative trading system with explicit separation of concerns: deterministic quantitative analysis, LLM-based synthesis, risk governance, and execution.

**Key Characteristics:**
- Per-instrument **single-pass LLM synthesis** — no tool calls during decision (all data precomputed)
- **Expert pipeline architecture** — specialized modules for technical analysis, forecasting, orderbook analysis
- **Stateful risk engine** — pre-trade gate validation, Kelly Criterion sizing, daily loss limits, consecutive-loss halts
- **MCP-based exchange integration** — modular OKX access via stdio transport with prompt injection defense
- **Cycle-based orchestration** — scheduled periodic analysis cycles (default 15 min) with async event handling
- **Persistent memory** — SQLite backend for trades, positions, signals, lessons; vector DB for semantic memory

## Layers

**Agent Orchestration (`agent/agent.py`):**
- Purpose: Thin orchestrator managing per-instrument analysis flow and session lifecycle
- Location: `agent/agent.py`
- Contains: CynosureAgent class, cycle scheduling, portfolio refresh, Telegram alerts
- Depends on: analyzer, synthesis, executor, position_monitor, reviewer; config; db; constellation
- Used by: main.py scheduler; receives MarketBrief and outputs trades

**Data Analysis (`analysis/`):**
- Purpose: Deterministic extraction of market signals — technical, fundamental, orderbook
- Location: `analysis/data_gatherer.py`, `analysis/technical_expert.py`, `analysis/orderbook_expert.py`, `analysis/forecaster.py`
- Contains: Parallel MCP data fetch, HFT expert signals (EMA/RSI/MACD/OFI/VWAP), TimesFM neural forecasting, L2 imbalance detection
- Depends on: constellation (MCP calls); db (signal history storage)
- Used by: analyzer.py to build MarketBrief; results are ~300–500 char summaries fed to LLM

**LLM Synthesis (`agent/synthesis.py`):**
- Purpose: Single-pass JSON trade decision from pre-computed MarketBrief
- Location: `agent/synthesis.py`
- Contains: run_synthesis (main LLM call), run_ensemble_check (sanity validation), run_devils_advocate (confidence challenge)
- Depends on: ollama (local LLM, Qwen3.5-4B default); Pydantic for schema validation
- Used by: analyzer.py during ticket analysis; outputs TradeProposal with action/confidence/reasoning

**Risk Governance (`risk/rules.py`, `risk/calibration.py`, `risk/correlation.py`):**
- Purpose: Pre-trade gate validation, position sizing, loss limits, circuit breakers
- Location: `risk/rules.py` (RiskEngine), `risk/calibration.py` (Kelly multipliers), `risk/correlation.py` (cross-position risk)
- Contains: TradeProposal validation, Kelly Criterion sizing, daily loss tracking, consecutive-loss halt, margin safety checks
- Depends on: db (performance history); config.RiskConfig (policy)
- Used by: executor.py pre-order, agent.py post-cycle (margin check)

**Execution (`agent/executor.py`):**
- Purpose: Order placement on OKX with OCO stop+TP configuration
- Location: `agent/executor.py`
- Contains: execute_trade (market/limit with stops), refresh_portfolio (equity fetch), get_current_price, get_position_contracts
- Depends on: constellation.call_tool (OKX MCP); db.py (position tracking); risk engine (sizing)
- Used by: analyzer.py (post-approval execution); outputs order result + P&L tracking

**Position Monitoring (`agent/position_monitor.py`):**
- Purpose: Continuous per-position lifecycle management (trailing stops, breakeven, stale exit, liquidation warnings)
- Location: `agent/position_monitor.py`
- Contains: run_position_monitor (liquidity checks, ATR trailing, stale detection, funding burden alerts)
- Depends on: constellation.call_tool (live price fetch); db.py (metadata persistence)
- Used by: agent.run_analysis_cycle (every cycle); mutates position_meta/trail_high in-place

**Exchange Integration (`constellation.py`, `exchange/okx_mcp.py`):**
- Purpose: MCP server management and tool routing to OKX
- Location: `constellation.py` (client), `exchange/okx_mcp.py` (server)
- Contains: ServerConnection (session lifecycle), sanitize_mcp_result (prompt injection defense), tool discovery/routing
- Depends on: mcp library (stdio transport); python-okx SDK
- Used by: all components needing market data or order execution

**Memory & Storage (`storage/memory.py`, `db.py`, `storage/memory_vector.py`):**
- Purpose: Persistent state (trades, positions, lessons, signals) + vector semantic memory
- Location: `storage/memory.py` (interface), `db.py` (SQLite backend), `storage/memory_vector.py` (Qdrant vector DB)
- Contains: Trade ledger, position snapshots, signal history, performance curves, lessons
- Depends on: sqlite3; qdrant-client (optional)
- Used by: risk engine (history checks), synthesis (signal history prompt), reviewer (daily summaries)

**Configuration (`config.py`):**
- Purpose: Centralized policy (risk limits, trading params, LLM settings, schedules)
- Location: `config.py`
- Contains: LLMConfig, RiskConfig, TradingConfig, ScheduleConfig, WatchdogConfig (dataclasses); hot-reload support
- Depends on: yaml, dotenv (reads config.yaml + .env)
- Used by: all components at init time

## Data Flow

**Analysis Cycle (every 15 minutes):**

1. **Cycle Start** (`agent.run_analysis_cycle`):
   - Fetch portfolio from OKX (equity, positions, margin ratio)
   - Check margin safety; halt trading if <1.20x
   - Load current market regime (BTC-based)
   - Load performance stats for today; inject perf alert into system prompt if needed

2. **Position Monitoring** (parallel):
   - For each open position: check liquidation proximity, stale sideways (>4h), funding burden
   - Update trailing stops if enabled (price > trail_high)
   - Mutate position_meta/trail_high dicts; persist to DB

3. **Per-Instrument Analysis** (parallel across watchlist):
   - **Data Gathering** (`analysis.data_gatherer.gather`):
     - Fetch ticker, candles (15m/1H/4H), orderbook, funding rate, OI, news, signal history
     - Parse technical signals via expert pipeline (EMA/RSI/MACD/OFI/VWAP/flow toxicity across 3 timeframes)
     - Run TimesFM forecast (1H→4H, 4H→24H)
     - Analyze L2 imbalance and whale walls
     - Return compact ~300–500 char MarketBrief

   - **Synthesis** (`agent.analyzer.analyze_ticker` → `agent.synthesis.run_synthesis`):
     - LLM receives: MarketBrief + signal history + system prompt (region-aware, perf-adjusted)
     - LLM outputs: JSON {action: BUY|SELL|SELL_ALL|HOLD, confidence, reasoning, signals_aligned, timeframes_aligned}
     - Validation: Pydantic schema + grammar-constrained decoding (ollama GBNF)
     - Ensemble check (optional second model) + Devil's Advocate (challenge if 0.65 ≤ confidence ≤ 0.80)

   - **Risk Approval** (`risk.rules.RiskEngine.validate`):
     - Check: correlation (vs open positions), confidence threshold, EV (edge > min_ev_threshold)
     - Size: Kelly Criterion multiplied by regime size_mult, vol multiplier, risk config limits
     - Gates: daily loss limit, max positions, max daily trades, max leverage, consecutive losses
     - Output: approved TradeProposal with sized notional or rejection

   - **Execution** (`agent.executor.execute_trade`):
     - Get live price (bid/ask/mid based on side)
     - Compute ATR-based stops (stop_loss_pct, take_profit_pct)
     - Place OCO order: market entry + algo SL + algo TP
     - Log trade to DB with reasoning, order result, initial PnL

4. **Cycle End**:
   - Update memory P&L tracker
   - Write agent state to JSON (for Telegram /state queries)
   - Schedule next cycle

**Daily Review (UTC 0:00):**
- Sync filled orders and outcome status (win/loss/open) from OKX
- Rebalance portfolio if needed
- Generate LLM lessons from closed trades (analysis of what worked/failed)
- Reset daily trading counters; carry forward non-daily halts

## State Management

**Position Metadata** (`position_meta` dict):
- Per-position: entry_price, tp_price, stop_pct, tp_pct, notional, trail_high, breakeven_done, opened_at
- Mutated in-place during position_monitor and executor
- Persisted to `db.position_meta` table
- Pruned when position closes (SL/TP hit, manual close)

**Trail High** (`trail_high` dict):
- Peak price per position since entry
- Updated every cycle if use_trailing_stop=True
- Used to compute trailing stop: max(trail_high - trail_pct%, entry_price)

**Daily P&L** (`memory.Memory._daily_pnl`):
- Updated every cycle from portfolio equity
- Reset at UTC midnight
- Checked against daily_loss_limit_pct; triggers halt if exceeded

**Risk State** (`risk.RiskEngine`):
- daily_trades: count of BUY actions (not sells)
- daily_pnl_pct: live P&L percentage
- trading_halted: boolean (set by loss limit, consecutive losses, manual /resume)
- _analysis_in_progress: per-ticker lock (prevents concurrent execution of same instrument)

## Key Abstractions

**MarketBrief:**
- Purpose: Compressed market summary (~300–500 chars) containing all signal components
- Examples: `analysis/data_gatherer.py:GatherResult.brief`
- Pattern: Returned by `data_gatherer.gather()`; passed to LLM in synthesis prompt

**TradeProposal:**
- Purpose: Parsed LLM decision with validation metadata
- Examples: `risk/rules.py:TradeProposal`
- Pattern: action (BUY|SELL|SELL_ALL|HOLD), confidence (0–1), signals_aligned (0–10), notional (sizing), stop/TP percentages

**TFSignal:**
- Purpose: Technical signals on single timeframe (15m/1H/4H)
- Examples: `analysis/technical_expert.py:TFSignal`
- Pattern: Contains EMA direction, RSI level, MACD state, OFI/toxicity, Supertrend, Bollinger position, ATR; direction is bullish/bearish/neutral

**GatherResult:**
- Purpose: Container for all analysis results from data_gatherer
- Examples: `analysis/data_gatherer.py:GatherResult`
- Pattern: brief (str), atr_pct_avg, tf_alignment, dominant_direction, tf_signals (list), direction_streak, timesfm forecasts

**RegimeConfig:**
- Purpose: Market-level policy override (bull/neutral/bear/extreme_fear)
- Examples: `analysis/regime.py:RegimeConfig`
- Pattern: Affects confidence_threshold, position_size_multiplier, allow_new_longs, vol_kelly_mult

## Entry Points

**Main Application (`main.py`):**
- Location: `/home/reverb/Desktop/Cynosure/main.py`
- Triggers: CLI with --once, --ticker INST_ID, --daemon, --backtest, --status
- Responsibilities: Parse args, init logging, load config, create constellation, spawn scheduler, run agent cycles

**Analysis Cycle (`agent.CynosureAgent.run_analysis_cycle`):**
- Location: `agent/agent.py` lines ~77–200
- Triggers: APScheduler every N minutes (default 15)
- Responsibilities: Refresh portfolio, check margin, position monitor, process watchlist in parallel, update memory

**Per-Ticker Analysis (`agent.analyzer.process_instrument`):**
- Location: `agent/analyzer.py`
- Triggers: Called for each watchlist item in run_analysis_cycle
- Responsibilities: gather → analyze_ticker → synthesis → risk validation → executor

**Session Open (`agent.reviewer.run_session_open`):**
- Location: `agent/reviewer.py`
- Triggers: Startup and after daily review
- Responsibilities: Sync portfolio, detect regime, apply regime overrides, send daily summary to Telegram

**Daily Review (`agent.reviewer.run_daily_review`):**
- Location: `agent/reviewer.py`
- Triggers: APScheduler at configured daily_review_hour (default UTC 0:00)
- Responsibilities: Close stale positions, sync fills, compute outcomes, generate lessons, write performance snapshot

## Error Handling

**Strategy:** Graceful degradation with comprehensive logging; no single error halts trading.

**Patterns:**

- **Data Fetch Failures** (`analysis/data_gatherer.py`): Missing data falls back to empty dict; brief is still generated with available signals (non-fatal)

- **LLM Synthesis Errors** (`agent/synthesis.py`): Grammar-constrained decoding with retry loop (ollama native); timeouts fall back to HOLD

- **MCP Call Failures** (`agent/executor.py:safe_call_tool`): Wrapped in try-except; returns empty dict; logged as debug, trading continues

- **OKX Order Rejections** (`agent/executor.py:execute_trade`): Caught and logged; order_result stored; trade still recorded as "rejected"

- **Liquidation Risk** (`agent/agent.py:run_analysis_cycle`): Margin check at cycle start; if <1.20x, halt all trading immediately + send alert

- **Risk Engine Rejections** (`risk/rules.py:validate`): Trade rejected silently; logged with reason; no order placed; cycle continues

- **Position Monitor Failures** (`agent/position_monitor.py`): Any exception in per-position checks is caught per-position; doesn't block other positions

## Cross-Cutting Concerns

**Logging:**
- Framework: Python logging with Rich handler (colored, multi-level)
- Pattern: Each module has `logger = logging.getLogger("cynosure.MODULE_NAME")` at top; log level set in config
- Output: Console (via RichHandler) + optional files (logs/trades.jsonl, logs/reasoning.jsonl, logs/debugging.txt)

**Validation:**
- Pydantic models for all external inputs (LLM output via `_LLMDecision`, config via dataclasses)
- Schema-enforced via ollama grammar-constrained decoding for LLM outputs
- Risk engine validates all TradeProposals before execution

**Authentication:**
- OKX SDK initialized from env vars: OKX_API_KEY, OKX_SECRET_KEY, OKX_PASSPHRASE, OKX_FLAG
- MCP servers (okx_mcp.py, status_mcp.py, telegram_bot.py) use stdio transport (no external network exposure)

**Observability:**
- State snapshots: memory/agent_state.json (updated every cycle for Telegram /state query)
- Trade ledger: memory/cynosure.db trades table (every executed order)
- Signal history: memory/cynosure.db signals table (raw expert outputs for calibration)
- Performance curve: memory/cynosure.db performance table (daily snapshots)
- Vector memory: memory/qdrant/ (semantic memory of lessons and patterns)

---

*Architecture analysis: 2026-03-25*
