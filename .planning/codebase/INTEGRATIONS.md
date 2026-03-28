# External Integrations

**Analysis Date:** 2026-03-25

## APIs & External Services

**Cryptocurrency Exchange:**
- OKX (Spot & Perpetual Swaps) - Primary trading venue
  - SDK/Client: `python-okx` v2.x (installed via pip)
  - Market Data: `okx.MarketData.MarketAPI`
  - Account & Positions: `okx.Account.AccountAPI`
  - Trading: `okx.Trade.TradeAPI`
  - Public Data: `okx.PublicData.PublicAPI`
  - File: `exchange/okx_mcp.py` (MCP wrapper), `exchange/__init__.py`
  - Tools exposed:
    - `get_ticker` - current price, bid/ask, 24h volume
    - `get_candles` - OHLCV bars (15m/1H/4H/daily)
    - `get_orderbook` - L2 depth snapshot
    - `get_funding_rate` - perpetual swap funding (current + predicted)
    - `get_open_interest` - contract OI in notional USD
    - `get_account` - USDT balance and total equity
    - `list_positions` - open positions with unrealized P&L
    - `create_order` - market/limit orders (notional USDT sizing)
    - `get_fills` - recent filled orders for outcome tracking
    - `get_instruments` - contract specs (ctVal, tickSz, lotSz)

**News & Sentiment (Optional):**
- Crypto News Headlines (API not specified, best-effort)
  - Captured via `_fetch_crypto_headlines()` in `analysis/sentiment.py`
  - Scored with VADER (vaderSentiment)
  - Returns bullish/bearish/neutral direction
  - Gracefully degrades to no-op if unavailable

## Data Storage

**Databases:**
- SQLite3 (built-in)
  - Location: `memory/cynosure.db`
  - Client: sqlite3 (standard library)
  - Schema in `db.py` lines 27-80
  - Tables:
    - `trades` - executed orders with reasoning, outcome, P&L
    - `positions` - current open positions snapshot
    - `signals` - computed technical/fundamental signals per cycle
    - `performance` - daily portfolio snapshots (equity curve)
    - `lessons` - LLM-generated lessons from trade review

**Vector Storage (Optional):**
- Qdrant (Vector Database)
  - Location: `memory/qdrant/` (local, file-based)
  - Client: `qdrant-client[fastembed]`
  - Purpose: Semantic search over past trading analyses
  - Embeddings: BAAI/bge-small-en-v1.5 (384-dim, fastembed)
  - Collection: `trading_reasoning` (cosine distance)
  - Gracefully disabled if qdrant-client not installed
  - File: `storage/memory_vector.py`

**File Storage:**
- Local filesystem only
  - Trade logs: `logs/trades.jsonl` (JSONL format for reference/debugging)
  - Reasoning logs: `logs/reasoning.jsonl` (analysis traces)
  - Config: `config.yaml`, `openclaw.yaml`
  - State: `memory/agent_state.json`, `memory/heartbeat.json`

**Caching:**
- In-memory caching via config parameters
  - Cache TTL: configurable (default 60 seconds)
  - No dedicated Redis/Memcached

## Authentication & Identity

**OKX Trading Account:**
- Auth method: API key + secret + passphrase (REST v5 API)
- Credentials stored in:
  - `config.yaml` (`apis.okx.*`) - main source during dev
  - `.env` file (alternative, git-ignored)
  - Environment variables (MCP server reads from env)
- Demo vs. Live mode:
  - `flag: "0"` - Live trading (real money)
  - `flag: "1"` - Simulated/demo trading (OKX testnet)
- Scope: Full trading access (authenticated via passphrase)
- No custom auth provider; direct OKX credentials only

**Telegram Bot Authentication:**
- Auth method: Telegram Bot Token (from @BotFather)
- Stored in: `config.yaml` (`watchdog.telegram_token`)
- Telegram Chat ID: stored in `config.yaml` (`watchdog.telegram_chat_id`)
- MCP Server: `status_mcp.py` exposes Telegram commands via OpenClaw
- Files: `interfaces/telegram_bot.py`, `monitoring/watchdog.py`

## Monitoring & Observability

**Error Tracking:**
- Logging only (no external error tracking service)
- All exceptions logged via `logging` module
- Per-module loggers: `cynosure.agent`, `cynosure.risk`, `cynosure.data`, etc.
- Rich formatting for readable terminal output

**Logs:**
- Standard logging to file and console
  - Console: Rich-formatted (colored, ASCII art)
  - Files:
    - Trade log: `logs/trades.jsonl` (all executed orders)
    - Reasoning log: `logs/reasoning.jsonl` (analysis traces)
  - Configuration: `config.yaml` (`logging.*`)
  - Level: INFO (default, configurable)

**Alerting:**
- Telegram alerts via `send_telegram_alert()` in `monitoring/watchdog.py`
  - Triggered on: halt, resume, system errors, stale heartbeat
  - Token & Chat ID from config
  - Uses `httpx` async client for `sendMessage` calls
- Process Watchdog: monitors heartbeat; sends alert if silent >N minutes
  - Heartbeat file: `memory/heartbeat.json`
  - Check interval: 60 seconds (configurable)
  - Max silence: 60 minutes (configurable)

**Health Check:**
- Heartbeat file: written every analysis cycle by agent
  - File: `memory/heartbeat.json`
  - Contains: timestamp and PID
- PID file: written at startup
  - File: `memory/cynosure.pid`
  - Used by watchdog to detect crashes
- Agent state file: written before each task
  - File: `memory/agent_state.json`
  - Shows current task and progress

## CI/CD & Deployment

**Hosting:**
- Local machine or Linux/Windows server
- Docker support available:
  - `Dockerfile` - container image with Python 3.12 + dependencies
  - `docker-compose.yml` - orchestrates Cynosure + Ollama containers

**CI Pipeline:**
- GitHub Actions (inferred from `.planning/` and test files)
- Test files present:
  - `tests/test_agent_fixes.py`
  - `tests/test_okx_mcp.py`
  - `tests/test_data_gatherer_skip.py`
  - `tests/test_asset_profile.py`
- No automated deployment (manual git pull + restart)

**Process Management:**
- systemd service (manual setup required)
- Windows: NSSM or Windows Service wrapper
- Supervisor or similar (manual setup)

## Environment Configuration

**Required Environment Variables:**
- `OKX_API_KEY` - OKX REST API key
- `OKX_SECRET_KEY` - OKX REST secret
- `OKX_PASSPHRASE` - OKX account passphrase
- `OKX_FLAG` - Trading mode ("0" = live, "1" = demo)

**Optional Environment Variables:**
- `TELEGRAM_TOKEN` - Bot token for alerts (can use config.yaml instead)
- `TELEGRAM_CHAT_ID` - Telegram user ID for alerts
- Python logging via environment (DEBUG, INFO, WARNING, ERROR)

**Secrets Location:**
- Primary: `config.yaml` (OKX credentials in plaintext — NOT recommended for production)
- Alternative: `.env` file (git-ignored, recommended)
- At runtime: MCP server reads from environment before startup

## Webhooks & Callbacks

**Incoming Webhooks:**
- None detected (polling-based architecture)
- No webhook endpoints exposed

**Outgoing Webhooks:**
- OKX event subscriptions (if enabled, not visible in config)
- Telegram alerts sent via HTTP POST to Telegram API
  - Endpoint: `https://api.telegram.org/bot{token}/sendMessage`
  - Method: POST with JSON body

**Real-Time Updates:**
- WebSocket streaming available (optional)
  - `monitoring/streamer.py` - CryptoStreamer for live feeds
  - Configurable in `config.yaml` (`streaming.enabled`)
  - Threshold-based: only alerts on >2% moves or 3x volume spikes
  - Cooldown: 15 minutes between alerts to same ticker

## MCP Server Architecture

**Primary MCP Servers (subprocess-based):**
- OKX MCP Server: `exchange/okx_mcp.py`
  - Spawned by Cynosure main agent
  - Provides tools for market data and order execution
  - Configured in `config.yaml` (`mcp_servers.okx`)

**Secondary MCP Servers (External, e.g., OpenClaw):**
- Status MCP Server: `status_mcp.py` (if exists)
  - Exposes portfolio, trades, halt/resume commands
  - Used by OpenClaw Telegram interface
- OKX MCP Server: shared with Cynosure agent

**Communication Protocol:**
- Standard Input/Output (stdio) over subprocesses
- JSON-RPC 2.0 messages
- Non-blocking async execution via `asyncio`

---

*Integration audit: 2026-03-25*
