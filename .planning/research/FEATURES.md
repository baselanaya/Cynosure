# Feature Landscape

**Domain:** Algorithmic trading system hardening and capability expansion (OKX perpetuals, Python async, Ollama LLM)
**Researched:** 2026-03-25
**Milestone scope:** Backtesting framework, anomaly alerting, strict LLM output validation, improved signal pipeline

---

## Feature Area 1: Backtesting Framework

The backtest goal is dual: (1) replay the full live pipeline against history to measure P&L / win rate / drawdown, and (2) validate individual signals — do EMA crossovers, RSI extreme reads, OFI spikes actually predict next-candle returns for the assets Cynosure trades?

### Table Stakes

Features without which the backtest is either unrunnable or produces misleading results that would make decisions worse than no backtest.

| Feature | Why Expected | Complexity | Notes |
|---------|--------------|------------|-------|
| Historical OHLCV data ingestion (15m/1H/4H) | Pipeline needs same timeframes as live | Low | OKX MCP already exposes `get_candles`; need bulk historical fetch or CSV ingestion |
| Realistic transaction cost modeling | Ignoring OKX's 0.02% maker / 0.05% taker fees makes every strategy look better than it is; slippage compounds on entry+exit | Low | Hard-code OKX fee tiers; model slippage as a fixed basis points spread (start with 5–10bps for perpetuals) |
| Lookahead-bias prevention | If signals see future candles, backtest is worthless | Medium | All signals must only use data up to bar `t`; no forward-fill across bar boundaries |
| Equity curve + P&L output | Without a curve there is nothing to evaluate | Low | Per-trade P&L, cumulative equity, running drawdown at each bar |
| Core performance metrics: Sharpe, max drawdown, win rate, profit factor | Industry baseline; any professional evaluating results expects these | Low | Sharpe (annualized), Calmar (return/max_dd), win rate, avg winner/loser ratio, profit factor |
| Funding rate cost inclusion | Perpetuals carry an 8-hour funding charge (positive ~92% of Q3 2025 on OKX); ignoring it significantly overstates long-side P&L on multi-day holds | Medium | Fetch historical funding rate per bar; deduct from position P&L at each 8h interval |
| Full signal pipeline re-execution (not simplified replay) | Simplified replay hides bugs in the synthesis path — the whole point is to catch real synthesis failures | High | Run `data_gatherer` → `technical_expert` → `synthesis` against historical data; requires mocking OKX MCP calls with stored candles |
| Deterministic seed for LLM calls during replay | LLM non-determinism corrupts reproducibility | Medium | Either record/replay LLM outputs, use temperature=0, or disable LLM and use signal-only heuristic path during backtest |

### Differentiators

Features that turn a basic backtest into an actually useful validation tool for Cynosure specifically.

| Feature | Value Proposition | Complexity | Notes |
|---------|-------------------|------------|-------|
| Per-signal information coefficient (IC) analysis | Reveals whether each indicator has genuine predictive power vs. correlation by chance. IC = Spearman rank correlation(signal_value_at_t, return_t+1). Alphalens-style approach. | Medium | Compute IC per signal (EMA direction, RSI level, OFI, VWAP deviation, CVD delta, etc.) over rolling windows; flag signals with IC < 0.03 as noise |
| Signal decay curve | IC degrades as lookahead horizon extends; if EMA crossover predicts t+1 but not t+4, only use it for short-horizon decisions | Medium | Compute IC at t+1, t+2, t+4, t+8, t+16 intervals; plot decay |
| Walk-forward validation | Single in-sample test is vulnerable to overfitting; walk-forward simulates real deployment by rolling the train window | High | Split into 80% train / 20% OOS windows; slide forward by 30 days; report per-window metrics |
| Regime-conditional performance breakdown | Strategy behaves differently in bull/bear/high-vol regimes; need to know where the edge lives | Medium | Tag each trade with prevailing BTC regime at entry; report Sharpe/win-rate by regime bucket |
| Per-asset performance breakdown | Some assets trend cleanly; others are noise; Cynosure should weight watchlist by backtest edge | Low | Report all metrics per symbol, not just aggregate |
| Backtest vs. live performance drift detection | Once live, compare live P&L against rolling backtest prediction; divergence >2 sigma signals model decay or a data bug | High | Requires backtesting on recent windows and storing baseline; compare to actual ledger |
| Side-by-side signal alignment comparison | Did the signal say BUY and outcome was profit? Track signal_aligned × actual_outcome correlation | Medium | Leverages existing `signals` table in SQLite; compare signal_aligned count vs trade outcome |

### Anti-Features

Features that look useful but are scope traps for this system.

| Anti-Feature | Why Avoid | What to Do Instead |
|--------------|-----------|-------------------|
| Tick-level or order-book simulation | HFT-style full order book replay (e.g., hftbacktest) is overkill for a 15-minute cycle system; adds massive complexity with zero benefit at this cadence | Bar-level OHLCV simulation with slippage estimate is correct for 15m+ strategies |
| Parameter grid search / hyperopt | Overfitting risk is extreme on short crypto history; grid-searching EMA periods or confidence thresholds will produce curve-fit parameters that fail immediately in live trading | Manual parameter inspection + IC analysis is safer |
| Multi-exchange historical data | Adding Binance or Bybit data widens scope to multi-exchange normalization; OKX data is what the live system uses | OKX-only data; accept narrower history if necessary |
| Automated strategy selection / switching | Backtest-driven model switching in a live system is a moving target and adds unverifiable runtime dependencies | Use backtest findings to manually update config.yaml thresholds |
| GUI / interactive charting | Web-based chart viewer is project-scope creep; Python tooling is sufficient | matplotlib/pandas for output; save to reports/ directory |
| Event-driven backtesting engine from scratch | Writing a custom event bus, broker simulator, and order manager is a 2-month project; existing architecture can be mocked more simply | Replay historical data as synchronous function calls through existing analysis modules |

### Feature Dependencies

```
Historical data ingestion → Full pipeline re-execution (data feeds the pipeline)
Full pipeline re-execution → Per-signal IC analysis (need signal values at each bar)
Per-signal IC analysis → Signal decay curve (IC values at multiple horizons)
Core performance metrics → Walk-forward validation (metrics must exist before windowing)
Funding rate cost inclusion → Core performance metrics (costs must be modeled before Sharpe is meaningful)
Per-asset breakdown → Walk-forward validation (both require the core metrics framework)
Regime-conditional breakdown → Backtest vs. live drift detection (regime tagging needed for both)
```

---

## Feature Area 2: Anomaly Alerting

The system already sends Telegram alerts on halt/resume. The gap is proactive health signal alerting — conditions that predict degraded behavior before a halt occurs.

### Table Stakes

| Feature | Why Expected | Complexity | Notes |
|---------|--------------|------------|-------|
| Exception storm detection | A sudden burst of exceptions (>N in M minutes) indicates something is wrong that isn't being caught as a trading halt — data pipeline failure, network partition, OKX API issue | Low | Rolling counter per exception category; alert if >5 exceptions of same type in 10 minutes |
| Price fetch failure alerting | Stale or missing prices are already a known fragile area (see PROJECT.md safety track); Telegram alert when `get_ticker` returns None/0/stale (>2x cycle TTL) | Low | Hook into price validation guards being added in safety track; emit alert after 2 consecutive failures per instrument |
| Lock timeout alerting | `_analysis_in_progress` per-ticker lock can deadlock if analysis crashes mid-flight; alert on lock held >2x expected cycle duration | Low | Wrap lock acquire with timeout; on timeout expiry, release + alert |
| Consecutive LLM failure alerting | 3+ consecutive LLM failures (parse error, timeout, schema rejection) signals model instability or GPU OOM — system is running blind on that ticker | Low | Counter per ticker; reset on success; alert at threshold (recommend 3); halt ticker analysis if >5 |
| Margin warning alert | Margin ratio below configurable threshold (e.g., 1.5x, above the 1.2x halt threshold) gives time to react before the circuit breaker fires | Low | Already checked at cycle start; add tiered alert at 1.5x and critical at 1.3x |
| Alert deduplication / cooldown | Without cooldown, a sustained degradation floods Telegram making it impossible to act; alerts within cooldown window for same condition should be suppressed | Low | Per-alert-type cooldown dict; default 15 minutes between repeated alerts of the same condition |

### Differentiators

| Feature | Value Proposition | Complexity | Notes |
|---------|-------------------|------------|-------|
| Alert severity tiers (WARNING / CRITICAL) | Allows distinguishing "watch this" from "act now"; reduces alert fatigue from treating all conditions as equal | Low | WARNING: price fetch failure, lock timeout, LLM failure streak; CRITICAL: exception storm, margin <1.3x, trading halt |
| Alert message context | Raw "exception occurred" is not actionable; include: exception type, frequency, affected ticker, last 3 log lines, cycle number | Low | Format message with structured fields; Telegram supports markdown for readability |
| Exception rate tracking (per module) | Different modules failing at different rates reveals where technical debt is concentrated; useful for prioritizing safety fixes | Medium | Rolling window counters keyed by `logger.name` (cynosure.agent, cynosure.risk, etc.) |
| Heartbeat gap alerting (existing watchdog enhancement) | Watchdog already checks heartbeat; make gap threshold configurable per-environment rather than hardcoded | Low | Add `watchdog.max_silence_seconds` to config with backward-compatible default |
| Alert on LLM schema rejection reason | "Rejected" is opaque; alerting on which Pydantic field failed (e.g., confidence out of range, action missing) guides prompt improvements | Low | Extract validation error from Pydantic ValidationError; include in alert message |

### Anti-Features

| Anti-Feature | Why Avoid | What to Do Instead |
|--------------|-----------|-------------------|
| External alerting services (PagerDuty, OpsGenie) | Adds external dependencies and credentials management for a single-operator system | Telegram is sufficient; it's already integrated and provides mobile push |
| Prometheus/Grafana metrics stack | Full observability stack is correct for team-operated systems; Cynosure is a single-process single-operator system | Structured log files + Telegram alerts are the correct observability layer here |
| Alert routing / escalation policies | Multi-tier escalation is for teams; single operator means all alerts go to one Telegram chat | Keep it simple: all alerts to the same chat; use message severity prefix (WARNING/CRITICAL) for triage |
| Machine learning-based anomaly detection | Statistical process control (rolling counts, thresholds) is sufficient and far simpler; ML anomaly detection adds training data requirements and model drift | Rule-based thresholds with configurable values in config.yaml |

### Feature Dependencies

```
Exception storm detection → Alert deduplication (storms by definition repeat; dedup required)
Consecutive LLM failure alerting → Alert severity tiers (LLM failures escalate through tiers)
Alert severity tiers → Alert message context (severity only useful if message explains context)
Price fetch failure alerting → Safety track price validation guards (alerting hooks into validation)
Lock timeout alerting → Safety track lock timeout fix (both address same lock mechanism)
```

---

## Feature Area 3: Strict LLM Structured Output Validation

The current system uses Pydantic + GBNF grammar-constrained decoding. The gap is silent defaults — fields that parse but are wrong (e.g., confidence defaults to 0.5, signals_aligned defaults to 0). These pass schema validation but represent garbage decisions.

### Table Stakes

| Feature | Why Expected | Complexity | Notes |
|---------|--------------|------------|-------|
| Required field presence enforcement | Every field in the TradeProposal schema must be explicitly populated by the LLM — no Optional fields with defaults that silently fill in | Low | Change Pydantic model: remove Optional/default on action, confidence, signals_aligned, timeframes_aligned; these must always be present |
| Range validation with hard rejection | confidence must be in [0,1]; signals_aligned must be in [0,10]; action must be one of {BUY, SELL, SELL_ALL, HOLD} — values outside these ranges are rejected, not clipped | Low | Add Pydantic field_validator with strict=True; raise ValidationError (not warning) on violation |
| Retry on schema rejection (not silent HOLD) | Current path: LLM parse failure → fall back to HOLD silently. New path: LLM parse failure → retry up to N times with clearer prompt → if still failing, emit HOLD with explicit "LLM_FAILED" reason logged and alerted | Medium | Wire rejection counter into consecutive LLM failure alerting (see Area 2); max 3 retries |
| Rejection reason logging | Every rejected response must log: the raw response text, the specific Pydantic validation error, and the retry attempt number | Low | Already have reasoning.jsonl; add structured rejection events |
| No silent default fills anywhere in synthesis path | Audit synthesis.py for any `.get(key, default)` or `or default` patterns on LLM output fields — these must all raise instead | Low | Code audit; replace with explicit key access that raises KeyError/AttributeError on missing |

### Differentiators

| Feature | Value Proposition | Complexity | Notes |
|---------|-------------------|------------|-------|
| Reasoning field minimum length validation | LLM outputs "OK" as reasoning to pass schema but provides no decision transparency; enforce min_length on reasoning field (recommend 20 chars) | Low | Add min_length constraint to Pydantic field; reject responses with degenerate reasoning |
| Confidence calibration tracking | Store schema-rejected attempts vs. accepted in signals table; if rejection rate for a ticker exceeds 30%, that ticker's LLM analysis is unreliable and should be flagged | Medium | Add `llm_rejection_rate` to per-ticker stats; surface in /state output |
| Schema version pinning | If schema evolves, old records in signals table become inconsistent; version-tag every stored synthesis output | Low | Add `schema_version: str` field to synthesis output before DB storage |
| Validation error taxonomy | Classify rejections: MISSING_FIELD, OUT_OF_RANGE, WRONG_TYPE, DEGENERATE_VALUE; use taxonomy to diagnose prompt quality issues | Low | Enum in synthesis.py; include in rejection log and alert |

### Anti-Features

| Anti-Feature | Why Avoid | What to Do Instead |
|--------------|-----------|-------------------|
| Replacing Ollama with cloud LLM for structured output | Cloud LLMs have native structured output support (OpenAI, Anthropic) but violate Cynosure's local-only inference constraint; adds internet dependency on the hot path | Keep Ollama + GBNF; fix validation layer around it |
| PydanticAI / instructor framework adoption | Adds a framework dependency that wraps Ollama in ways incompatible with existing GBNF grammar forcing; the existing ollama Python client with format="json" is sufficient | Tighten existing Pydantic models and synthesis.py validation logic |
| Semantic validation of reasoning (NLI) | Checking if reasoning "makes sense" via a second LLM or NLI model doubles inference cost and latency on the hot path | Structural validation (length, field presence, range) is the right boundary; semantic quality is a review concern |
| Infinite retry loop | Unbounded retries block the cycle for one instrument indefinitely; affects all other instruments | Hard cap at 3 retries; HOLD with explicit failure reason on exhaustion |

### Feature Dependencies

```
Required field presence enforcement → Retry on schema rejection (must know what failed to retry)
Retry on schema rejection → Consecutive LLM failure alerting (Area 2) (failure count feeds alerting)
Rejection reason logging → Confidence calibration tracking (need rejection data to compute rates)
No silent defaults → Required field presence enforcement (prerequisite: fields must be required)
```

---

## Feature Area 4: Improved Signal Pipeline

The existing pipeline covers: EMA (3TF), RSI (3TF), MACD (3TF), OFI/flow toxicity, VWAP deviation, TimesFM neural forecast, L2 imbalance, whale walls, funding rate (current), OI (snapshot), news sentiment. The question is: what signals with genuine alpha have been left on the table?

### Table Stakes

These signals are expected by any serious crypto perpetuals trading system and their absence is a gap.

| Feature | Why Expected | Complexity | Notes |
|---------|--------------|------------|-------|
| Funding rate regime signal (not just raw rate) | Raw funding rate is already fetched; the signal is whether it is extreme (>0.05% / 8h = crowded long) or deeply negative (crowded short) — these are contrarian signals. Research confirms funding rate >0.01% threshold statistically precedes corrections | Low | Categorize current_rate into: NORMAL (<0.01%), ELEVATED (0.01–0.05%), EXTREME (>0.05%), NEGATIVE (<-0.005%); include category in MarketBrief |
| Open interest change signal (delta OI, not just level) | OI level alone is ambiguous; OI *change* in the last bar relative to recent average reveals positioning acceleration. Rising OI + rising price = trend continuation; rising OI + falling price = short buildup; falling OI + falling price = capitulation | Low | Fetch OI for current and previous bar; compute delta_oi_pct; classify the combination pattern |
| CVD divergence detection | CVD (cumulative volume delta = market buys - market sells) diverging from price reveals absorption by passive limit orders vs. actual directional conviction. Divergence setups (price up, CVD down) are documented reversal signals in crypto literature | Medium | Requires trade-by-trade or aggressor-side data from OKX; may require additional MCP tool or aggregation from orderbook flow |
| Supertrend confirmation | Supertrend is already in TFSignal struct per architecture docs; verify it is actively used in MarketBrief construction and LLM prompt — if not, wire it in | Low | Audit `technical_expert.py`; Supertrend is in TFSignal but may not be in brief string |

### Differentiators

Signals that provide genuine additional information beyond what EMA/RSI/MACD/OFI/VWAP already cover.

| Feature | Value Proposition | Complexity | Notes |
|---------|-------------------|------------|-------|
| Liquidation heatmap proximity | When price approaches dense liquidation clusters (mapped by OI concentration at price levels), moves tend to accelerate as cascading forced closes trigger. This is a momentum-amplification signal specific to perpetuals | High | Requires external data source (Coinglass API) or estimation from OI distribution; high value but non-trivial to implement without paid data |
| Funding rate divergence across exchanges (BTC-specific) | When BTC funding rate on OKX diverges >0.1% from Binance, arbitrage pressure builds and price tends to mean-revert within 1–3 bars. Only applies to BTC | High | Requires Binance or Bybit funding rate fetch; adds exchange dependency; worthwhile only for BTC |
| Volatility regime (realized vol vs. implied vol ratio) | When realized vol (ATR-based) is expanding relative to recent norm, trend-following signals are more reliable; when contracting, mean-reversion signals are more reliable. Already have ATR; need rolling ATR normalization | Low | Compute `atr_percentile_30d` = current ATR vs. 30-day rolling ATR distribution; low/mid/high regime label |
| Basis / spot premium signal | Perpetual price vs. spot index spread (the "basis") widens in aggressive futures-led moves and contracts in spot-led moves. Extreme premium (>0.3%) historically precedes reversion | Medium | Fetch spot index price from OKX PublicData; compare to perp price; compute basis_pct |
| Multi-asset correlation regime | If BTC suddenly decorrelates from the altcoin watchlist (corr drops from 0.8 to 0.2 in one session), the regime has shifted and all signals are unreliable until restabilized | Medium | Compute rolling pairwise correlations between watchlist instruments using last N candles; flag decorrelation events |
| Realized volatility regime classification | Classify vol regime per instrument: LOW_VOL (range-bound, mean-revert favored), NORMAL_VOL, HIGH_VOL (trend-follow favored), CRISIS_VOL (avoid new positions). Kelly sizing should reflect regime | Low | ATR percentile relative to 30-day rolling window; already have ATR in TFSignal; just needs normalization |
| Consecutive directional bars (momentum persistence) | When price closes same direction for N consecutive bars (e.g., 4+ consecutive bullish 15m bars), momentum persistence is measurably higher. Complements EMA which lags; `direction_streak` already exists in GatherResult | Low | `direction_streak` is already computed in `GatherResult`; verify it is included in MarketBrief string and LLM prompt |

### Anti-Features

| Anti-Feature | Why Avoid | What to Do Instead |
|--------------|-----------|-------------------|
| On-chain metrics (exchange netflows, whale wallet tracking) | On-chain data requires blockchain node access or paid APIs (Glassnode, Nansen); latency is hours not minutes; irrelevant at 15min cycle granularity | Focus on exchange-native derivatives signals (funding, OI, CVD) which have the same sub-minute latency as price data |
| Social sentiment NLP (Twitter/X scraping) | Regulatory risk of scraping, high noise-to-signal ratio, latency mismatch (social moves after price, not before at 15min cycles). VADER sentiment already exists in the codebase as optional | Keep existing optional news headline sentiment; don't add social scraping |
| Options market signals (put/call ratio, volatility surface) | OKX has options market but signal derivation requires options pricing models; complexity is high and the live system doesn't have options exposure | Out of scope unless a dedicated options-aware module is planned |
| High-frequency microstructure (sub-second tape reading) | VPIN and L2 imbalance are already in the pipeline; sub-second tape reading requires WebSocket streaming with HFT infrastructure — incompatible with 15min cycle design | Existing OFI and VPIN-analog (flow toxicity) in `technical_expert.py` is the right granularity |
| Neural network feature engineering (autoencoders, embeddings for signals) | TimesFM already provides neural forecasting; adding signal autoencoders or representation learning requires training infrastructure out of scope for this milestone | Use TimesFM outputs already computed; additional neural layers require training pipeline |
| Sentiment from LLM-based news summarization | Adds LLM call on every news headline on the hot path; doubles inference time; existing VADER is faster and adequate for directional sentiment | VADER sentiment is sufficient; if improving, replace with a lightweight pre-trained financial sentiment classifier (FinBERT) as an optional enhancement |

### Feature Dependencies

```
Funding rate regime signal → (no new dependencies; extends existing funding rate fetch)
OI change signal → (no new dependencies; requires two consecutive OI fetches — add to data_gatherer)
CVD divergence → OKX MCP trade aggressor data (new MCP tool or orderbook flow aggregation required)
Volatility regime classification → ATR already in TFSignal (low dependency; just computation)
Basis signal → OKX PublicData spot index (new MCP tool call; low complexity)
Liquidation heatmap → External paid data source (high external dependency; defer)
Multi-asset correlation regime → Per-instrument candle history in memory (medium; needs rolling candle store)
Direction streak → direction_streak in GatherResult (already exists; just needs wiring to brief)
Supertrend → TFSignal.supertrend (already computed; audit brief construction)
```

---

## MVP Recommendation

**Prioritize (in this order):**

1. **Strict LLM structured output validation** — Highest safety impact; silent defaults have caused undetected bad trades (per PROJECT.md). All changes are additive to existing synthesis.py. Estimated: 1–2 days.

2. **Anomaly alerting (core 6 table stakes)** — Builds directly on Telegram infrastructure already in place. Exception storm + LLM failure + lock timeout alerts provide immediate operational value. Estimated: 2–3 days.

3. **Backtesting framework (core: data ingestion + cost model + pipeline replay + core metrics)** — Start with table stakes only: bar-level replay, fee modeling, funding cost, Sharpe/drawdown output. Walk-forward and IC analysis are Phase 2. Estimated: 1–2 weeks.

4. **Signal pipeline improvements (low-complexity first)** — Direction streak wiring, Supertrend audit, funding rate regime categorization, volatility regime classification are all low complexity and extend existing data that is already fetched. OI delta and basis signal are medium complexity but high value. CVD divergence is medium-high complexity; defer unless OKX MCP supports aggressor-side data. Estimated: 3–5 days for the low/medium items.

**Defer to next milestone:**
- Walk-forward backtesting (requires core backtest to be stable first)
- Per-signal IC analysis (requires backtest data collection over time)
- Liquidation heatmap proximity (requires paid external data)
- CVD divergence (requires new MCP tooling or streaming data)
- Multi-asset correlation regime (requires rolling candle store)

---

## Sources

- [Comprehensive Guide to Crypto Futures Indicators - CryptoCred, Medium](https://medium.com/@cryptocreddy/comprehensive-guide-to-crypto-futures-indicators-f88d7da0c1b5)
- [Realistic Backtesting: Transaction Costs, Slippage, Walk-Forward - Hyper Quant](https://www.hyper-quant.tech/research/realistic-backtesting-methodology)
- [Top 7 Metrics for Backtesting Results - LuxAlgo](https://www.luxalgo.com/blog/top-7-metrics-for-backtesting-results/)
- [Backtesting Biases and How To Avoid Them - Auquan, Medium](https://medium.com/auquan/backtesting-biases-and-how-to-avoid-them-776180378335)
- [Information Coefficient and Alphalens in Python - PyQuant News](https://www.pyquantnews.com/free-python-resources/real-factor-alpha-how-to-measure-it-with-information-coefficient-and-alphalens-in-python)
- [Outrunning Signal Decay with High-Velocity Backtesting - KX](https://kx.com/blog/outrunning-signal-decay-high-velocity-backtesting/)
- [Comprehensive 2025 Guide to Backtesting AI Crypto Strategies - 3Commas](https://3commas.io/blog/comprehensive-2025-guide-to-backtesting-ai-trading)
- [Funding Rate in Crypto 2025: Complete Guide - CryptoProfitCalc](https://cryptoprofitcalc.com/funding-rate-in-crypto-2025-complete-guide-to-perpetual-futures-formulas-signals-strategies/)
- [How Derivatives Market Signals Predict Crypto Trends - Gate.io](https://web3.gate.com/crypto-wiki/article/how-do-derivatives-market-signals-predict-crypto-market-trends-funding-rates-open-interest-and-liquidation-data-in-2025-20251222)
- [How CVD Can Transform Your Trading Strategy - Bookmap](https://bookmap.com/blog/how-cumulative-volume-delta-transform-your-trading-strategy)
- [Bitcoin Wild Moves: Order Flow Toxicity and Price Jumps - ScienceDirect (2025)](https://www.sciencedirect.com/science/article/pii/S0275531925004192)
- [VPIN and Real-Time Order Toxicity - VisualHFT](https://www.visualhft.com/blog/vpin-real-time-order-toxicity-what-your-execution-stack-cannot-see)
- [Microstructure and Market Dynamics in Crypto Markets - Cornell/Easley](https://stoye.economics.cornell.edu/docs/Easley_ssrn-4814346.pdf)
- [Retries, Fallbacks, and Circuit Breakers in LLM Apps - Portkey.ai](https://portkey.ai/blog/retries-fallbacks-and-circuit-breakers-in-llm-apps/)
- [Reliable Structured Output from Local LLMs - Markaicode](https://markaicode.com/ollama-structured-output-pipeline/)
- [A Practical Guide on Structuring LLM Outputs with Pydantic - DEV Community](https://dev.to/devasservice/a-practical-guide-on-structuring-llm-outputs-with-pydantic-50b4)
- [Sharpe, Sortino and Calmar Ratios for Crypto - XBTO](https://www.xbto.com/resources/sharpe-sortino-and-calmar-a-practical-guide-to-risk-adjusted-return-metrics-for-crypto-investors)
- [State of Crypto Perpetuals Market - CoinGecko 2025](https://assets.coingecko.com/reports/2025/CoinGecko-State-of-Crypto-Perpetuals-Market.pdf)
- [NautilusTrader - production-grade backtest/live parity engine](https://nautilustrader.io/)
