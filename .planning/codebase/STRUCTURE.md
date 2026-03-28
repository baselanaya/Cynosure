# Codebase Structure

**Analysis Date:** 2026-03-25

## Directory Layout

```
/home/reverb/Desktop/Cynosure/
├── agent/                  # Agent orchestration and execution (thin wrapper + submodules)
├── analysis/               # Quantitative signal extraction (expert pipeline)
├── exchange/               # OKX API integration (MCP server)
├── finetune/               # Model fine-tuning utilities (optional)
├── interfaces/             # User interfaces (Telegram bot, dashboard, status)
├── logs/                   # Trade and reasoning logs (JSONL format)
├── memory/                 # Persistent state (SQLite DB + vector DB)
├── monitoring/             # Health checks and alerts (watchdog, streamer)
├── prompts/                # LLM system prompts and decision builders
├── risk/                   # Risk governance (validation, sizing, limits)
├── storage/                # Memory interface and persistence layers
├── tests/                  # Unit and integration tests
├── agent.py                # Legacy: original single-file agent (deprecated, see agent/)
├── backtest.py             # Backtester for offline performance analysis
├── close_and_reset.py      # Utility: close all positions and reset state
├── config.py               # Configuration loader with hot-reload
├── config.yaml             # Active configuration file
├── constellation.py        # MCP server orchestration and tool routing
├── db.py                   # SQLite database layer
├── docker-compose.yml      # Local infrastructure (Qdrant, Ollama, OKX sim)
├── halt.py                 # Utility: emergency halt command
├── main.py                 # Application entry point
├── utils.py                # Shared utilities (JSON parsing, state writing)
└── requirements.txt        # Python dependencies
```

## Directory Purposes

**`agent/` — Agent Orchestration and Execution (7 modules):**
- Purpose: Core trading loop abstracted into focused submodules; thin orchestrator delegates to specialists
- Contains: Per-instrument pipeline orchestration, synthesis, execution, position monitoring, session reviews
- Key files:
  - `agent.py`: CynosureAgent class — scheduler callbacks, portfolio refresh, risk checks
  - `analyzer.py`: Per-ticker analysis pipeline (gather → synthesize → validate → execute)
  - `synthesis.py`: LLM single-pass decision (run_synthesis, ensemble check, devil's advocate)
  - `executor.py`: Order placement, portfolio fetch, price sampling
  - `position_monitor.py`: Trailing stops, breakeven migration, stale exit detection, liquidation warnings
  - `reviewer.py`: Daily/weekly reviews, session initialization

**`analysis/` — Quantitative Signal Extraction (10 modules):**
- Purpose: Deterministic expert pipeline; no LLM, pure technical/fundamental computation
- Contains: Data gathering, technical analysis, forecasting, orderbook analysis, regime detection, sentiment
- Key files:
  - `data_gatherer.py`: Parallel MCP fetch → expert pipeline → compact MarketBrief
  - `technical_expert.py`: EMA/RSI/MACD/OFI/VWAP/Supertrend/Bollinger/ATR across 15m/1H/4H
  - `orderbook_expert.py`: L2 imbalance, whale wall detection, bid-ask toxicity
  - `forecaster.py`: TimesFM neural network directional forecasts (1H→4H, 4H→24H)
  - `asset_profile.py`: Instrument classification (CRYPTO/STOCK/COMMODITY)
  - `regime.py`: Market regime detection (BULL/NEUTRAL/BEAR/EXTREME_FEAR) from BTC signals
  - `scanner.py`: Opportunity scanner (not used in main flow; optional add-on)
  - `sentiment.py`: Fear & Greed Index, news sentiment, liquidation data
  - `outcome_tracker.py`: Sync filled orders and compute trade outcomes
  - `signal_quality.py`: Signal reliability calibration (planned feature)

**`risk/` — Risk Governance (5 modules):**
- Purpose: Pre-trade gate validation, position sizing, loss limits, circuit breakers
- Contains: RiskEngine state machine, Kelly Criterion sizing, correlation checks
- Key files:
  - `rules.py`: RiskEngine (daily loss, consecutive losses, max positions, confidence gate), TradeProposal validation
  - `calibration.py`: Kelly Criterion multipliers based on recent win rate and Sharpe ratio
  - `correlation.py`: Cross-position correlation check (skip new position if highly correlated with open)
  - `signal_quality.py`: Per-signal reliability weighting (optional)

**`storage/` — Memory and Persistence (3 modules):**
- Purpose: Unified interface to persistent state; backend abstraction (SQLite + optional Qdrant)
- Contains: Trade ledger, position snapshots, lessons, signal history
- Key files:
  - `memory.py`: Memory class — portfolio cache, daily P&L tracking, trade recording
  - `memory_vector.py`: Qdrant vector DB interface for semantic memory (lessons, patterns)

**`exchange/` — OKX API Integration (2 modules):**
- Purpose: MCP server exposing OKX tools; modular exchange integration
- Contains: OKX MarketData/Account/Trade API bindings
- Key files:
  - `okx_mcp.py`: MCP server (stdio transport) — 10 tools (ticker, candles, orderbook, funding, OI, account, positions, create_order, fills, instruments)

**`monitoring/` — Health Checks and Alerts (3 modules):**
- Purpose: Watchdog heartbeat, streamer for opportunity alerts, Telegram notifications
- Contains: Periodic health checks, startup/shutdown detection, alert routing
- Key files:
  - `watchdog.py`: Heartbeat tracking, Telegram alert dispatch, process state files
  - `streamer.py`: Optional opportunity streamer (high-volatility instruments)

**`prompts/` — LLM System Prompts (3 modules):**
- Purpose: Centralized prompt management; context blocks for different asset classes
- Contains: System prompt builder, performance-aware instruction injection, devil's advocate challengers
- Key files:
  - `trading_system.py`: build_system_prompt (asset-class context, risk instructions, decision framework)
  - `devils_advocate.py`: Challenge prompt for uncertain BUY decisions

**`interfaces/` — User-Facing UIs (4 modules):**
- Purpose: Telegram bot, dashboard, status MCP server
- Contains: Command handlers, real-time status queries
- Key files:
  - `telegram_bot.py`: /start, /status, /resume, /halt, /portfolio, /trades commands
  - `status_mcp.py`: MCP server exposing agent state as tools (for external clients)
  - `dashboard.py`: Placeholder for web UI (optional)

**`logs/` — Trade and Reasoning Logs:**
- Purpose: Append-only audit trail in JSONL format
- Contents:
  - `trades.jsonl`: Every executed trade with full reasoning and order result
  - `reasoning.jsonl`: LLM synthesis reasoning for each ticker analyzed
  - `debugging.txt`: Ad-hoc debug logs

**`memory/` — Persistent State:**
- Purpose: Application runtime state (SQLite DB, vector DB, process metadata)
- Contents:
  - `cynosure.db`: SQLite tables (trades, positions, signals, performance, lessons, position_meta, settings)
  - `qdrant/`: Vector DB for semantic memory (optional; requires Qdrant service)
  - `agent_state.json`: Current agent state snapshot (updated every cycle for /state queries)
  - `cynosure.pid`: Process ID file (for watchdog)
  - `heartbeat.json`: Timestamp of last successful cycle (for watchdog)

**`tests/` — Unit and Integration Tests:**
- Purpose: Test coverage for core modules
- Key files:
  - `test_asset_profile.py`: Instrument classification tests
  - `test_data_gatherer_skip.py`: Data gathering resilience (graceful degradation)
  - `test_agent_fixes.py`: Agent behavior tests
  - `test_okx_mcp.py`: OKX MCP server tests

## Key File Locations

**Entry Points:**
- `main.py`: Application entry point — CLI argument parsing, scheduler init, main loop
- `agent.py`: Legacy monolithic agent (deprecated; use `agent/agent.py` instead)

**Configuration:**
- `config.py`: Config loader with hot-reload support (reads config.yaml + .env)
- `config.yaml`: Active configuration (model, risk limits, schedule, trading params)
- `config.example.yaml`: Template configuration

**Core Logic:**
- `agent/agent.py`: Agent orchestrator (cycle scheduling, portfolio refresh, margin checks)
- `agent/analyzer.py`: Per-ticker analysis pipeline
- `agent/synthesis.py`: LLM synthesis pipeline
- `agent/executor.py`: Order execution
- `risk/rules.py`: Risk engine and validation
- `analysis/data_gatherer.py`: Data gathering and MarketBrief building
- `constellation.py`: MCP server orchestration and tool routing
- `db.py`: SQLite database layer (trades, positions, signals, performance)
- `utils.py`: Shared utilities (JSON parsing, state writing)

**Testing:**
- `tests/`: Unit tests for key modules
- `backtest.py`: Offline backtester for strategy evaluation

## Naming Conventions

**Files:**
- Core modules: `lowercase_with_underscores.py` (e.g., `data_gatherer.py`, `position_monitor.py`)
- Configuration: `config.py`, `config.yaml`
- Tests: `test_*.py` (pytest convention)
- Utilities: `utils.py`, `halt.py`, `close_and_reset.py`

**Directories:**
- Component areas: `lowercase` (e.g., `agent/`, `analysis/`, `risk/`)
- Data/logs: `lowercase` (e.g., `logs/`, `memory/`, `storage/`)

**Functions:**
- Public functions: `lowercase_with_underscores` (e.g., `gather()`, `refresh_portfolio()`)
- Private/internal: `_leading_underscore` (e.g., `_atr_stops()`, `_parse_json()`)
- Async functions: standard naming; use `async def` keyword

**Classes:**
- PascalCase (e.g., `CynosureAgent`, `RiskEngine`, `MarketBrief`, `TradeProposal`)
- Internal classes: `_LeadingUnderscore` (e.g., `_LLMDecision`)

**Variables:**
- Local/module vars: `lowercase_with_underscores`
- Constants: `UPPERCASE_WITH_UNDERSCORES` (e.g., `DB_PATH`, `SCHEMA`)
- Dict keys: `lowercase_with_underscores` (e.g., `position_meta`, `trail_high`)

## Where to Add New Code

**New Feature (e.g., risk rule, signal type):**
- Primary code: Determine the layer:
  - New analysis signal → `analysis/` (add to existing module or create `analysis/my_signal.py`)
  - New risk rule → `risk/rules.py` (add method to RiskEngine or validation function)
  - New position action → `agent/executor.py` (add to execute_trade logic)
- Tests: `tests/test_my_feature.py`
- Integration point: Update `agent/analyzer.py` if it affects the per-ticker pipeline

**New Component/Module (e.g., new exchange, new LLM integration):**
- If exchange: Create `exchange/my_exchange_mcp.py` with MCP server
  - Update `constellation.py` to discover and connect the server
  - Add tools to `config.yaml` MCPServers section
- If LLM alternative: Create `prompts/my_llm_config.py` or modify `config.py` LLMConfig
  - Update `agent/synthesis.py` to handle new model (e.g., API format differences)
- Tests: `tests/test_my_module.py`

**Utilities/Helpers:**
- Shared across modules: Add to `utils.py`
- Module-specific: Keep in the module (e.g., helper functions in `analysis/technical_expert.py`)
- Risk/position math: Add to `risk/calibration.py` or `agent/analyzer.py` (_atr_stops, _count_bullish_signals)

**Configuration/Policy:**
- Risk limits: `config.py` RiskConfig dataclass; read at agent init
- Trading params: `config.py` TradingConfig; read at cycle start
- Prompts: `prompts/trading_system.py`; called during cycle
- Schedules: `config.py` ScheduleConfig; APScheduler configured from it

## Special Directories

**`logs/` (generated, not committed):**
- Purpose: JSONL audit trail
- Generated: Written by `storage/memory.py` (append_trade_log, append_reasoning_log)
- Committed: No (added to .gitignore)
- Consumed: Used for analysis, debugging, and historical review

**`memory/` (generated, not committed):**
- Purpose: Runtime state persistence
- Generated: Written by `db.py`, `storage/memory_vector.py`, `agent.py` (_write_agent_state)
- Committed: No (added to .gitignore)
- Consumed: Read on startup to recover state (trades, positions, P&L baseline)

**`tests/` (committed):**
- Purpose: Automated test coverage
- Contains: Unit tests (asset_profile, data_gatherer) and integration tests (OKX MCP, agent)
- Run: `pytest` or `python -m pytest tests/`

**`.claude/` (generated, not committed):**
- Purpose: Claude Code internal state
- Generated: By Claude Code IDE
- Committed: No (added to .gitignore)

**`finetune/` (committed, optional):**
- Purpose: Model fine-tuning data export and pipeline
- Contains: Training data generation from trade history, Qwen3 fine-tune scripts
- Run: `python finetune/export_training_data.py` to generate dataset

**`.planning/` (generated by GSD orchestrator):**
- Purpose: Agent-generated planning documents (ARCHITECTURE.md, STRUCTURE.md, etc.)
- Generated: By `/gsd:map-codebase` and `/gsd:plan-phase`
- Consumed: By `/gsd:execute-phase` to guide code generation
- Committed: Yes (useful for team context)

---

*Structure analysis: 2026-03-25*
