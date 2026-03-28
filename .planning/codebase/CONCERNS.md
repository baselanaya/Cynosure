# Codebase Concerns

> Technical debt, known issues, and fragile areas identified during codebase mapping.

## Critical Issues

### 1. Mutable State Dict Patterns
- **Location:** Position tracking throughout `agent/` package
- **Issue:** State dicts passed by reference without defensive copying — mutations in one place unexpectedly affect others
- **Risk:** Silent data corruption during concurrent position updates

### 2. Global State in Forecaster / Vector Memory
- **Location:** Forecaster and vector memory modules
- **Issue:** Lazy model loading via module-level globals — not thread-safe
- **Risk:** Race conditions when multiple coroutines trigger initialization simultaneously

### 3. Bare Exception Handlers
- **Location:** Multiple modules across codebase
- **Issue:** Generic `except Exception` blocks suppress real failures silently
- **Risk:** Errors swallowed without logging, making debugging extremely difficult

### 4. Float Conversion Silent Failures
- **Location:** Price fetching / API integration layer
- **Issue:** Zero prices returned from API failures not caught before downstream use
- **Risk:** Zero-price trades — orders placed with incorrect notional values

### 5. Portfolio Refresh Race Condition
- **Location:** Position monitor / margin calculation
- **Issue:** Margin ratio calculated on stale portfolio snapshot during concurrent refresh
- **Risk:** Incorrect risk calculations leading to wrong position sizing or false margin alerts

## High-Priority Issues

### 6. Devil's Advocate Size Reduction Not Validated
- **Location:** `agent/synthesis.py`
- **Issue:** Reduced notional from devil's advocate check may fall below exchange minimum order sizes
- **Risk:** Orders rejected by exchange after passing internal validation

### 7. Prompt Injection Defense Partial
- **Location:** LLM synthesis / DB storage pipeline
- **Issue:** LLM output not sanitized before being stored to database
- **Risk:** Prompt injection payloads persisted and potentially re-executed

### 8. OKX Credentials in Module Globals
- **Location:** OKX integration module
- **Issue:** API credentials stored in module-level globals — recoverable from process memory dumps
- **Risk:** Credential exposure in crash dumps or memory profiling tools

## Performance Concerns

### 9. TimesFM Inference Serialized
- **Location:** Forecaster / TimesFM integration
- **Issue:** Transformer inference blocks the `gather()` call — no parallelization
- **Risk:** Throughput bottleneck during multi-ticker analysis

### 10. Vector Embedding on Hot Path
- **Location:** Memory / vector store module
- **Issue:** Per-trade embedding generation adds ~100ms latency on the critical path
- **Risk:** Slow trade execution during high-frequency decision making

## Fragile Areas

### 11. Ticker Analysis Lock Without Timeout
- **Location:** Agent orchestration / ticker analysis
- **Issue:** Async lock acquired but never times out — hangs permanently if analysis crashes mid-execution
- **Risk:** Dead agent requiring manual restart

### 12. Candle Parsing
- **Location:** Data ingestion / OKX market data
- **Issue:** Candle parsing lacks robust validation — malformed responses cause silent failures
- **Risk:** Stale or incorrect OHLCV data used in signal generation

### 13. Position Metadata Assumptions
- **Location:** `agent/position_monitor.py`
- **Issue:** Position metadata fields assumed present without existence checks
- **Risk:** KeyError crashes during unusual position states (partial fills, liquidations)

### 14. Regime Detection Brittleness
- **Location:** Market regime / signal layer
- **Issue:** Regime detection uses hard-coded thresholds without dynamic calibration
- **Risk:** Misclassification during unusual market conditions

## Security Notes

- OKX API credentials should be loaded from environment only, never cached in module state
- LLM outputs should be sanitized before any DB write
- No evidence of input validation on webhook/API entry points (if any exist)

## Technical Debt

| Area | Debt | Priority |
|------|------|----------|
| Error handling | Bare excepts throughout | High |
| State management | Mutable dict passing | High |
| Thread safety | Global model state | High |
| Validation | Missing min-order-size check | Medium |
| Performance | Serialized inference | Medium |
| Security | Credential storage | High |

---
*Mapped: 2026-03-25*
