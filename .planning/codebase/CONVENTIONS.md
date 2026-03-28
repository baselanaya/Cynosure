# Coding Conventions

**Analysis Date:** 2026-03-25

## Naming Patterns

**Files:**
- Module files: `snake_case.py` (e.g., `data_gatherer.py`, `technical_expert.py`)
- Subpackage files: organized by domain (e.g., `agent/`, `analysis/`, `risk/`, `storage/`, `monitoring/`)
- Test files: `test_<module>.py` (e.g., `test_okx_mcp.py`, `test_agent_fixes.py`)

**Functions:**
- Public functions: `snake_case` (e.g., `gather()`, `analyze()`, `check_correlation()`)
- Private/internal functions: leading underscore `_snake_case()` (e.g., `_safe_call_tool()`, `_atr_stops()`, `_fetch_fear_greed()`)
- Async functions: same naming, no special prefix (e.g., `async def gather()`, `async def run_analysis_cycle()`)

**Variables:**
- Local variables: `snake_case` (e.g., `inst_id`, `notional_usdt`, `portfolio_value`)
- Instance variables: `snake_case` with leading underscore for private (e.g., `self._position_meta`, `self._trail_high`, `self._margin_ratio`)
- Constants: `UPPER_SNAKE_CASE` (rare; most config is in dataclass fields)
- Dictionary keys: `snake_case` (e.g., `{"inst_id": "BTC-USDT-SWAP", "side": "buy", "sz_contracts": 2.0}`)

**Types & Classes:**
- Classes: `PascalCase` (e.g., `CynosureAgent`, `TradeProposal`, `RiskEngine`, `MarketBrief`)
- Dataclasses and Pydantic models: `PascalCase` (e.g., `_LLMDecision`, `GatherResult`, `TFSignal`, `Candle`)
- Type hints: use `from typing import` (e.g., `Optional[float]`, `Literal["BUY", "SELL"]`)
- Type unions: use pipe syntax in Python 3.10+ (e.g., `AssetClass | None`)

## Code Style

**Formatting:**
- Line length: ~100 chars (soft limit, not enforced by linter config visible in repo)
- Indentation: 4 spaces (standard Python)
- No visible `.editorconfig` or `.prettierrc` — style enforced through code review

**Linting:**
- No `.pylintrc` or `.flake8` found — linting not explicitly configured
- Follows PEP 8 conventions implicitly
- Type hints are used throughout but not strictly enforced by mypy (no config visible)

**Imports:**
- Standard library first: `import asyncio`, `import json`, `import logging`, `from datetime import datetime`
- Third-party: `import yaml`, `from pydantic import BaseModel`, `import ollama`, `import pandas`
- Local imports: relative within package (e.g., `from analysis import data_gatherer`) or absolute from root (e.g., `import db`, `from config import Config`)
- No wildcard imports (`from x import *`)

## Import Organization

**Order:**
1. Standard library (`asyncio`, `json`, `logging`, `os`, `re`, `datetime`, `dataclasses`, etc.)
2. Third-party (`pydantic`, `yaml`, `ollama`, `pandas`, `httpx`, `rich`, etc.)
3. Local project modules (`from analysis import`, `from config import`, `import db`, etc.)

**Path Aliases:**
- No explicit path aliases (no `@` imports like TypeScript)
- Relative imports within packages: `from . import technical_expert` (in `analysis/__init__.py`)
- Absolute imports from root: `from config import Config`, `import db`
- Subpackage imports: `from agent import analyzer`, `from agent.synthesis import _run_synthesis()`

## Error Handling

**Patterns:**
- Fail-safe pattern: catch broad `Exception`, log, return empty dict or default value — never raise to caller
  ```python
  try:
      data = await constellation.call_tool("okx__get_ticker", {"inst_id": inst_id})
  except Exception as e:
      logger.debug(f"[{inst_id}] Data fetch failed (non-fatal): {e}")
      return {}
  ```
- Pydantic validation: use `field_validator()` for schema constraints (see `_LLMDecision` in `agent.py`)
  ```python
  @field_validator("reasoning", mode="before")
  @classmethod
  def strip_reasoning(cls, v):
      return str(v).strip()[:500] if v else "No reasoning provided."
  ```
- Retries not explicit in code — handled at MCP/tool layer
- No custom exception classes; rely on standard library `ValueError`, `TypeError`, `RuntimeError`, `ValidationError`
- Async errors: use `asyncio` exception handling, `AsyncMock` in tests

**Critical guards:**
- Check result dicts for `"error"` key before accessing: `if "error" not in result: ...`
- Use `.get()` with defaults: `portfolio.get("cash", 0.0)` (default must be safe — 0, not portfolio_value)
- Guard against None: `if cancel_result and cancel_result.get("cancelled"): ...`

## Logging

**Framework:** `logging` module (standard library)

**Logger setup:**
```python
import logging
logger = logging.getLogger("cynosure.<module_name>")
```

**Patterns:**
- Info level for major events: `logger.info(f"Seeded daily P&L from DB: {self.daily_pnl_pct:.2f}%")`
- Debug for details: `logger.debug(f"[{inst_id}] Data fetch failed (non-fatal): {e}")`
- Warning for recoverable issues: `logger.warning(f"Could not seed daily state from DB: {e}")`
- All logging includes context (ticker, error details, numeric values formatted with f-strings)
- No print() statements in production code (use logging)

## Comments

**When to Comment:**
- Module-level docstrings: always present, explain architecture and flow
- Function docstrings: use `"""docstring"""` (multi-line) for complex functions, skip for simple ones
- Inline comments: sparingly, only for non-obvious logic (e.g., why a specific number, why a guard exists)
- TODO/FIXME: not observed in codebase

**JSDoc/TSDoc:**
- Not used (Python project); docstrings are plain text, not ReST or Google style
- Example from `agent.py`:
  ```python
  """
  Cynosure Agent — expert-pipeline + single-pass LLM synthesis.

  Per-instrument flow:
    1. data_gatherer.gather() → MarketBrief
    2. _run_synthesis() → JSON decision
    3. Risk engine validates
    4. Execute via OKX MCP
    5. Log to SQLite
  """
  ```

## Function Design

**Size:**
- Small functions preferred (10–50 lines typical)
- Longer functions (100–200 lines) acceptable for orchestration/complex logic (e.g., `run_analysis_cycle()`, `_run_position_monitor()`)

**Parameters:**
- Positional args for required inputs (e.g., `def gather(inst_id: str, constellation, config)`)
- Type hints on all parameters and return type
- No *args/**kwargs in public API; use explicit params
- Private functions may use dict args for optional fields (e.g., `_place_algo_order(order_dict)`)

**Return Values:**
- Explicit return type hints (e.g., `-> dict`, `-> Optional[TradeProposal]`, `-> GatherResult`)
- Return dicts for semi-structured data (e.g., tool results, brief summaries)
- Return dataclass instances for structured data (e.g., `TFSignal`, `GatherResult`, `TradeProposal`)
- Return `Optional[X]` for functions that may return None on error (return `None`, not empty dict)
- Early returns accepted for guard clauses

## Module Design

**Exports:**
- No explicit `__all__` declarations observed; all public functions implicitly exported
- Dataclasses and models are module-level, importable by name
- Private functions (leading `_`) hidden by convention

**Barrel Files:**
- Minimal use of `__init__.py` for re-exports
- Example: `agent/__init__.py` is near-empty; direct imports preferred (e.g., `from agent.analyzer import`)
- `analysis/__init__.py` lists submodules but doesn't re-export

**Import in tests:**
- Tests import internal functions directly: `from exchange.okx_mcp import _place_algo_order`
- Tests patch at module level: `patch("agent.agent.db")` (note: `agent.agent` is the subpackage module)

## Async/Await Conventions

**Async functions:**
- Used extensively for I/O-bound work (MCP tool calls, DB, HTTP)
- Naming: no special prefix; just `async def function_name()`
- Gathering: use `asyncio.gather()` for parallel operations
  ```python
  results = await asyncio.gather(
      safe(constellation.call_tool("okx__get_ticker", {...})),
      safe(constellation.call_tool("okx__get_candles", {...})),
      ...
  )
  ```
- Error handling in async: same `try/except` pattern, but catches `asyncio` exceptions too
- Async context managers: `async with` not observed; use `await` for direct calls

**Testing async:**
- Use `@pytest.mark.asyncio` decorator
- Use `async def test_*()` for async test functions
- Use `asyncio.run()` for invoking async code from sync tests
- Mock async functions with `AsyncMock` from `unittest.mock`

## Dataclasses & Pydantic

**Dataclasses:**
- Used for simple data containers with `@dataclass` decorator
- Example: `Candle`, `TFSignal`, `TechnicalReport` in `technical_expert.py`
- No validation in dataclass; validation happens elsewhere (e.g., in analyzer)

**Pydantic models:**
- Used for LLM output validation (e.g., `_LLMDecision` in `agent.py`)
- Field constraints: `Field(ge=0, le=10)` for ranges, `Field(min_length=10)` for strings
- Custom validators: use `@field_validator()` with `mode="before"` for pre-processing
- JSON schema generation: Pydantic models generate schema for ollama grammar-constrained decoding

## Configuration

**Pattern:**
- Dataclass-based config hierarchy in `config.py`
- Config loaded at startup: `from config import Config`
- Hot-reload support: config object passed to functions/objects
- No global state; config injected into class constructors (e.g., `CynosureAgent.__init__(config)`)
- YAML loaded in `config.py` with fallback to defaults

## String Formatting

**Style:**
- F-strings preferred: `f"Value: {value:.2f}%"` (Python 3.6+)
- Format specifiers: `:.2f` for floats, `:.4g` for scientific notation, `:.0f` for ints
- Multi-line strings: triple-quoted docstrings and raw strings for complex text
- No `.format()` or `%` formatting observed

---

*Convention analysis: 2026-03-25*
