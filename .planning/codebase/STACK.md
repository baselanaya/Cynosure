# Technology Stack

**Analysis Date:** 2026-03-25

## Languages

**Primary:**
- Python 3.12 - Complete codebase implementation

## Runtime

**Environment:**
- Python 3.12+
- Virtual environment: `venv/`

**Package Manager:**
- pip
- Lockfile: `requirements.txt` (present)

## Frameworks

**Core Application:**
- FastAPI 0.120+ - Web dashboard and REST endpoints (`dashboard` config, `main.py` line 120)
- APScheduler (AsyncIOScheduler) - Task scheduling, 24/7 cycle execution (`main.py` line 19, `config.py` line 68)

**LLM Integration:**
- Ollama - Local LLM inference (qwen3.5:4b or qwen3.5:9b, configurable)
  - Base URL: `http://localhost:11434` (default, configurable in `config.yaml`)
  - No GPU required; CPU capable but slower

**Model Finalization (Optional):**
- Unsloth - Fast LoRA fine-tuning on NVIDIA (`requirements.txt` line 44)
- Transformers - HuggingFace model loading
- PEFT - LoRA adapters
- TRL - Training reinforcement learning
- Bitsandbytes - Quantized model operations
- Datasets - Training data utilities

**Async/Concurrency:**
- asyncio - Event loop and async execution throughout

## Key Dependencies

**Critical:**
- mcp (Anthropic Model Context Protocol) - Agent tool binding framework (`requirements.txt` line 2, `exchange/okx_mcp.py`)
- python-okx - OKX exchange API client v5 (`requirements.txt` line 31, `exchange/okx_mcp.py` line 46-54)
- pydantic - Data validation and config dataclasses (`requirements.txt` line 28, `config.py` line 16+)

**Infrastructure:**
- SQLite - SQLite3 builtin, database storage (`db.py` line 18, `memory/cynosure.db`)
- qdrant-client[fastembed] - Vector memory for semantic search (`storage/memory_vector.py` line 26, optional)
  - Embeddings: BAAI/bge-small-en-v1.5 (384-dim)
  - Vector DB: Qdrant (local, file-based at `memory/qdrant/`)

**Data Processing:**
- pandas - Time series and OHLCV manipulation
- numpy - Numerical arrays
- python-dateutil - Date parsing and manipulation
- pytz - Timezone handling

**HTTP & Networking:**
- httpx - Async HTTP client for external API calls
- aiohttp - Async HTTP for websockets (monitoring)
- websockets - WebSocket protocol support
- requests (via python-okx SDK) - REST fallback

**Sentiment & Analysis:**
- vaderSentiment - Lexicon-based sentiment scoring on news (`analysis/sentiment.py` line 17)

**Configuration & Runtime:**
- python-dotenv - Load `.env` files (`config.py` line 10)
- pyyaml - YAML config parsing (`config.yaml`, `openclaw.yaml`)
- watchdog - File monitoring for hot-reload (`requirements.txt` line 8)
- rich - Terminal output formatting (ASCII art, tables, logging)
- uvicorn - ASGI server for FastAPI dashboard

## Configuration

**Environment:**
- Load from `.env` file or environment variables via `python-dotenv` (`config.py` line 12)
- YAML configuration: `config.yaml` (live trading settings, risk, schedule, API keys)
- Hot-reload support: `ConfigWatcher` watches `config.yaml` for changes during runtime

**Key Configuration Files:**
- `config.yaml` - All trading parameters, risk limits, watchlist, OKX API credentials
- `.env` - Alternative to inline API keys (optional, git-ignored)
- `openclaw.yaml` - OpenClaw Telegram bot configuration
- `config.example.yaml` - Template with safe defaults

**Build:**
- No compiled build required (pure Python)
- Optional: Docker support via `Dockerfile` and `docker-compose.yml`

## Platform Requirements

**Development:**
- Python 3.12 with pip
- Ollama installed and running locally (`http://localhost:11434`)
- OKX API account (demo or live)
- Optional: NVIDIA GPU for model fine-tuning (unsloth prefers NVIDIA)

**Production:**
- Same as development (no compilation step)
- Ollama running on deployment machine
- OKX live API keys
- SQLite database file on persistent storage (`memory/cynosure.db`)
- Telegram bot token (for alerts and UI)

**Memory/Storage:**
- SQLite database: ~1.1 MB base (`memory/cynosure.db`)
- Qdrant vector DB: ~50-100 MB for typical trade history (grows with time)
- Trade logs: JSONL files in `logs/` directory (kept for reference)

## Deployment Model

**Execution:**
- Long-running daemon via `python main.py`
- Single-shot cycle via `python main.py --once`
- Backtest via `python main.py --backtest` (uses `backtest.py`)
- Telegram bot: separate process `python interfaces/telegram_bot.py`
- Process watchdog: optional separate `python monitoring/watchdog.py`

**Scheduling:**
- APScheduler manages:
  - Analysis cycles: every N minutes (configurable, default 15 min)
  - Opportunity scanner: every N minutes (configurable, default 60 min)
  - Daily review: at specified UTC hour (default 00:00)
  - Session open: on daemon startup and after daily review

---

*Stack analysis: 2026-03-25*
