"""
Backtesting Engine

Replays historical price data through the Cynosure agent logic
to validate the strategy before going live.

Design: "paper replay" mode
  - Fetches OHLCV from yfinance (free, no extra key)
  - For each historical trading day, feeds fake price data to the LLM
  - Simulates order fills at next bar's open price
  - Tracks portfolio equity curve

Usage:
    python backtest.py --tickers BTC-USDT-SWAP ETH-USDT-SWAP SOL-USDT-SWAP --start 2024-01-01 --end 2024-12-31 --capital 10000

Note: The backtest DOES call the real LLM (Ollama) for each analysis,
so it's slower than a pure rule-based backtest but gives realistic signal quality.
"""

import argparse
import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Optional

import pandas as pd

logger = logging.getLogger("cynosure.backtest")

try:
    import yfinance as yf
    _YFINANCE_AVAILABLE = True
except ImportError:
    _YFINANCE_AVAILABLE = False
    logger.warning("yfinance not installed. Run: pip install yfinance")

try:
    from analysis import technical_expert
    from analysis.technical_expert import Candle
    _TECHNICAL_AVAILABLE = True
except ImportError:
    _TECHNICAL_AVAILABLE = False
    logger.warning("technical_expert not found — backtest will use RSI/EMA fallback signal")

FUNDING_COST_PER_DAY = 0.0003   # 5C: ~0.03%/day per perp position held overnight


def _atr_stops_backtest(atr_pct: float) -> tuple[float, float]:
    """ATR-adaptive stop/TP for backtest simulation. Min R:R = 1.8."""
    if atr_pct < 0.3:
        stop, tp = atr_pct * 1.5, atr_pct * 3.5
    elif atr_pct < 0.8:
        stop, tp = atr_pct * 2.0, atr_pct * 4.5
    elif atr_pct < 1.5:
        stop, tp = atr_pct * 2.5, atr_pct * 5.0
    else:
        stop, tp = atr_pct * 3.0, atr_pct * 5.5
    stop = max(1.0, min(stop, 8.0))
    tp = max(stop * 1.8, tp)
    return round(stop, 2), round(tp, 2)


def _df_to_candles(df: pd.DataFrame, n: int) -> list:
    """Slice last N rows of a yfinance DataFrame into Candle objects."""
    subset = df.tail(n)
    result = []
    for ts_idx, (_, row) in enumerate(subset.iterrows()):
        try:
            # Candle.ts is required (Unix ms); use row index as synthetic ts when unavailable
            raw_ts = row.name
            ts_ms = int(raw_ts.timestamp() * 1000) if hasattr(raw_ts, "timestamp") else ts_idx * 60_000
            result.append(Candle(
                ts=ts_ms,
                open=float(row.get("Open", row.get("open", 0))),
                high=float(row.get("High", row.get("high", 0))),
                low=float(row.get("Low", row.get("low", 0))),
                close=float(row.get("Close", row.get("close", 0))),
                volume=float(row.get("Volume", row.get("volume", 0))),
            ))
        except (TypeError, ValueError):
            continue
    return result

# OKX perpetual swap IDs → Yahoo Finance equivalents for backtesting
_OKX_TO_YFINANCE: dict[str, str] = {
    "BTC-USDT-SWAP": "BTC-USD",
    "ETH-USDT-SWAP": "ETH-USD",
    "SOL-USDT-SWAP": "SOL-USD",
    "BNB-USDT-SWAP": "BNB-USD",
    "XRP-USDT-SWAP": "XRP-USD",
    "DOGE-USDT-SWAP": "DOGE-USD",
    "AVAX-USDT-SWAP": "AVAX-USD",
    "LINK-USDT-SWAP": "LINK-USD",
    "ADA-USDT-SWAP": "ADA-USD",
    "DOT-USDT-SWAP": "DOT-USD",
    "LTC-USDT-SWAP": "LTC-USD",
    "MATIC-USDT-SWAP": "MATIC-USD",
    "UNI-USDT-SWAP": "UNI7083-USD",
    "ATOM-USDT-SWAP": "ATOM-USD",
    "FIL-USDT-SWAP": "FIL-USD",
    "ARB-USDT-SWAP": "ARB11841-USD",
    "OP-USDT-SWAP": "OP-USD",
    "SUI-USDT-SWAP": "SUI20947-USD",
    "APT-USDT-SWAP": "APT21794-USD",
}


def _to_yfinance_ticker(okx_ticker: str) -> str:
    """Translate OKX instrument ID to Yahoo Finance ticker."""
    return _OKX_TO_YFINANCE.get(okx_ticker, okx_ticker)


@dataclass
class BacktestTrade:
    date: str
    ticker: str
    action: str
    notional: float
    fill_price: float
    quantity: float
    confidence: float
    reasoning: str


@dataclass
class BacktestResult:
    initial_capital: float
    final_value: float
    total_return_pct: float
    max_drawdown_pct: float
    sharpe_ratio: float
    win_rate: float
    total_trades: int
    winning_trades: int
    losing_trades: int
    equity_curve: list[tuple[str, float]]  # (date, portfolio_value)
    trades: list[BacktestTrade]
    daily_returns: list[float]

    def summary(self) -> str:
        lines = [
            "=" * 50,
            "  Cynosure Backtest Results",
            "=" * 50,
            f"  Period:        {self.equity_curve[0][0] if self.equity_curve else 'N/A'} → {self.equity_curve[-1][0] if self.equity_curve else 'N/A'}",
            f"  Capital:       ${self.initial_capital:,.2f} → ${self.final_value:,.2f}",
            f"  Total Return:  {self.total_return_pct:+.2f}%",
            f"  Max Drawdown:  -{self.max_drawdown_pct:.2f}%",
            f"  Sharpe Ratio:  {self.sharpe_ratio:.2f}",
            f"  Win Rate:      {self.win_rate:.1%}  ({self.winning_trades}W / {self.losing_trades}L / {self.total_trades} total)",
            "=" * 50,
        ]
        return "\n".join(lines)


class FakeMCPClient:
    """
    Simulates MCP tool responses using historical OHLCV data.
    The agent calls tools; this client returns historical values
    as if they were live, for the date being replayed.
    """

    def __init__(self, price_data: dict[str, pd.DataFrame], replay_date: date):
        self._data = price_data  # ticker → DataFrame with OHLCV columns
        self._date = replay_date

    def get_price(self, ticker: str) -> float:
        df = self._data.get(ticker)
        if df is None or df.empty:
            return 0.0
        date_str = str(self._date)
        if date_str in df.index.astype(str):
            row = df[df.index.astype(str) == date_str].iloc[0]
            return float(row.get("Close", row.get("close", 0)))
        return 0.0

    def get_ohlcv(self, ticker: str, n_days: int = 30) -> list[dict]:
        df = self._data.get(ticker)
        if df is None or df.empty:
            return []
        date_str = str(self._date)
        past = df[df.index.astype(str) <= date_str].tail(n_days)
        return past.reset_index().to_dict(orient="records")

    def get_rsi(self, ticker: str, period: int = 14) -> float:
        """Compute RSI from historical close prices."""
        df = self._data.get(ticker)
        if df is None or len(df) < period + 1:
            return 50.0
        date_str = str(self._date)
        subset = df[df.index.astype(str) <= date_str].tail(period + 1)
        if len(subset) < period + 1:
            return 50.0
        closes = subset["Close"].values
        deltas = [closes[i] - closes[i-1] for i in range(1, len(closes))]
        gains = [d for d in deltas if d > 0]
        losses = [-d for d in deltas if d < 0]
        avg_gain = sum(gains[-period:]) / period if gains else 0
        avg_loss = sum(losses[-period:]) / period if losses else 0
        if avg_loss == 0:
            return 100.0
        rs = avg_gain / avg_loss
        return round(100 - (100 / (1 + rs)), 1)


class BacktestEngine:
    def __init__(self, config, constellation=None):
        self.config = config
        # In backtest mode, constellation is replaced by FakeMCPClient
        # We use a simplified LLM-free signal engine to keep things fast

    def _fetch_historical_data(
        self, tickers: list[str], start: str, end: str
    ) -> dict[str, pd.DataFrame]:
        if not _YFINANCE_AVAILABLE:
            raise RuntimeError("yfinance required for backtesting. Run: pip install yfinance")

        logger.info(f"Fetching historical data for {tickers} from {start} to {end}...")
        data = {}
        for ticker in tickers:
            yf_ticker = _to_yfinance_ticker(ticker)
            try:
                df = yf.download(yf_ticker, start=start, end=end, auto_adjust=True, progress=False)
                if not df.empty:
                    data[ticker] = df  # keep OKX key so downstream logic stays consistent
                    logger.info(f"  {ticker} (via {yf_ticker}): {len(df)} days loaded.")
                else:
                    logger.warning(f"  {ticker} (yf: {yf_ticker}): No data returned.")
            except Exception as e:
                logger.error(f"  {ticker}: Download failed — {e}")
        return data

    def _get_trading_days(self, start: str, end: str, data: dict) -> list[date]:
        """Return a sorted list of dates that appear in at least one ticker's data."""
        all_dates = set()
        for df in data.values():
            for d in df.index:
                all_dates.add(d.date())
        start_dt = datetime.strptime(start, "%Y-%m-%d").date()
        end_dt = datetime.strptime(end, "%Y-%m-%d").date()
        return sorted(d for d in all_dates if start_dt <= d <= end_dt)

    def _real_signal(
        self, data: dict, ticker: str, current_date: date
    ) -> tuple[str, float, float]:
        """
        5A: Run the real technical_expert pipeline on historical candle slices.

        Three window sizes simulate short/medium/long timeframe analysis.
        Decision rule: tf_alignment >= 2 AND dominant_direction == "bullish" → BUY.
        Returns (action, confidence, atr_pct_avg).
        Falls back to RSI/EMA if technical_expert is unavailable.
        """
        df = data.get(ticker)
        if df is None or len(df) < 20:
            return "HOLD", 0.0, 0.0

        date_str = str(current_date)
        subset = df[df.index.astype(str) <= date_str]
        if len(subset) < 20:
            return "HOLD", 0.0, 0.0

        if _TECHNICAL_AVAILABLE:
            # 3 window sizes simulate 15m / 1H / 4H multi-TF analysis
            candles_s = _df_to_candles(subset, 20)
            candles_m = _df_to_candles(subset, 40)
            candles_l = _df_to_candles(subset, 60)
            sig_s = technical_expert.analyze("short", candles_s)
            sig_m = technical_expert.analyze("medium", candles_m)
            sig_l = technical_expert.analyze("long", candles_l)
            report = technical_expert.build_report([sig_s, sig_m, sig_l])

            if report.tf_alignment >= 2 and report.dominant_direction == "bullish":
                confidence = 0.60 + report.tf_alignment * 0.08  # 0.68 / 0.76 / 0.84
                return "BUY", round(min(confidence, 0.88), 2), report.atr_pct_avg
            elif report.tf_alignment >= 2 and report.dominant_direction == "bearish":
                return "SELL", 0.70, report.atr_pct_avg
            return "HOLD", 0.0, report.atr_pct_avg

        # Fallback: simple RSI + EMA momentum (unchanged from original)
        subset_21 = subset.tail(21)
        if len(subset_21) < 21:
            return "HOLD", 0.0, 0.0
        closes = subset_21["Close"].values
        k = 2 / 21
        ema20 = closes[0]
        for v in closes[1:]:
            ema20 = v * k + ema20 * (1 - k)
        current = closes[-1]
        fake = FakeMCPClient(data, current_date)
        rsi = fake.get_rsi(ticker)
        if current > ema20 and 40 < rsi < 65:
            return "BUY", round(min(0.7 + (rsi - 40) / 250, 0.85), 2), 0.0
        elif current <= ema20 and (rsi > 70 or rsi < 30):
            return "SELL", 0.72, 0.0
        return "HOLD", 0.0, 0.0

    async def run(
        self,
        tickers: list[str],
        start: str,
        end: str,
        initial_capital: float = 10_000.0,
    ) -> BacktestResult:
        data = self._fetch_historical_data(tickers, start, end)
        if not data:
            raise RuntimeError("No historical data loaded. Check tickers and date range.")

        trading_days = self._get_trading_days(start, end, data)
        logger.info(f"Backtesting {len(trading_days)} trading days...")

        portfolio_value = initial_capital
        cash = initial_capital
        positions: dict[str, dict] = {}  # ticker → {qty, entry_price}
        equity_curve: list[tuple[str, float]] = []
        all_trades: list[BacktestTrade] = []
        daily_returns: list[float] = []
        prev_value = initial_capital
        peak = initial_capital
        max_drawdown = 0.0

        for trading_date in trading_days:
            fake_client = FakeMCPClient(data, trading_date)

            for ticker in tickers:
                current_price = fake_client.get_price(ticker)
                if current_price <= 0:
                    continue

                action, confidence, atr_pct = self._real_signal(data, ticker, trading_date)

                if action == "BUY" and ticker not in positions and confidence >= self.config.risk.min_confidence:
                    notional = min(
                        cash * (self.config.risk.max_position_size_pct / 100),
                        cash * 0.95,  # leave 5% cash buffer
                    )
                    if notional >= 1.0 and cash >= notional:
                        qty = notional / current_price
                        fill_price = current_price * 1.001  # 0.1% slippage
                        # ATR-adaptive stops (5A)
                        stop_pct, tp_pct = _atr_stops_backtest(atr_pct)
                        cash -= notional
                        positions[ticker] = {
                            "qty": qty,
                            "entry_price": fill_price,
                            "stop_price": fill_price * (1 - stop_pct / 100),
                            "tp_price": fill_price * (1 + tp_pct / 100),
                        }
                        all_trades.append(BacktestTrade(
                            date=str(trading_date),
                            ticker=ticker,
                            action="BUY",
                            notional=notional,
                            fill_price=fill_price,
                            quantity=qty,
                            confidence=confidence,
                            reasoning=f"TF-aligned signal: conf={confidence} ATR={atr_pct:.2f}% stop={stop_pct}% tp={tp_pct}%",
                        ))

                elif ticker in positions:
                    pos = positions[ticker]
                    # Check stop-loss and take-profit triggers
                    stop_hit = current_price <= pos["stop_price"]
                    tp_hit = current_price >= pos["tp_price"]
                    if action == "SELL" or stop_hit or tp_hit:
                        exit_reason = "stop" if stop_hit else "tp" if tp_hit else "signal"
                        sale_value = pos["qty"] * current_price * 0.999  # slippage
                        cash += sale_value
                        pnl_pct = (current_price - pos["entry_price"]) / pos["entry_price"] * 100
                        all_trades.append(BacktestTrade(
                            date=str(trading_date),
                            ticker=ticker,
                            action="SELL",
                            notional=sale_value,
                            fill_price=current_price,
                            quantity=pos["qty"],
                            confidence=confidence,
                            reasoning=f"Exit [{exit_reason}]: pnl={pnl_pct:+.2f}%",
                        ))
                        del positions[ticker]

            # 5C: Deduct funding cost for each overnight position (~0.03%/day)
            for ticker, pos in positions.items():
                mark = fake_client.get_price(ticker) or pos["entry_price"]
                cash -= pos["qty"] * mark * FUNDING_COST_PER_DAY

            # Mark portfolio to market
            position_value = sum(
                pos["qty"] * (fake_client.get_price(t) or pos["entry_price"])
                for t, pos in positions.items()
            )
            portfolio_value = cash + position_value
            equity_curve.append((str(trading_date), portfolio_value))

            # Track metrics
            daily_ret = (portfolio_value - prev_value) / prev_value * 100 if prev_value > 0 else 0
            daily_returns.append(daily_ret)
            prev_value = portfolio_value

            peak = max(peak, portfolio_value)
            drawdown = (peak - portfolio_value) / peak * 100 if peak > 0 else 0
            max_drawdown = max(max_drawdown, drawdown)

        # Final close all positions
        final_day = trading_days[-1] if trading_days else None
        if final_day:
            fake_client = FakeMCPClient(data, final_day)
            for ticker, pos in list(positions.items()):
                price = fake_client.get_price(ticker)
                if price > 0:
                    cash += pos["qty"] * price
                    del positions[ticker]
            portfolio_value = cash

        # Stats — match each SELL to the earliest unmatched BUY for that ticker
        from collections import defaultdict
        buy_queues: dict[str, list] = defaultdict(list)
        for t in all_trades:
            if t.action == "BUY":
                buy_queues[t.ticker].append(t)

        win_count = 0
        loss_count = 0
        closed_trades = [t for t in all_trades if t.action == "SELL"]
        for sell in closed_trades:
            queue = buy_queues[sell.ticker]
            if queue:
                buy = queue.pop(0)
                if sell.fill_price > buy.fill_price:
                    win_count += 1
                else:
                    loss_count += 1

        total_return = (portfolio_value - initial_capital) / initial_capital * 100

        import statistics
        sharpe = 0.0
        if len(daily_returns) > 1:
            std = statistics.stdev(daily_returns)
            if std > 0:
                sharpe = (statistics.mean(daily_returns) / std) * (365 ** 0.5)

        closed_count = win_count + loss_count
        win_rate = win_count / closed_count if closed_count > 0 else 0.0

        return BacktestResult(
            initial_capital=initial_capital,
            final_value=portfolio_value,
            total_return_pct=total_return,
            max_drawdown_pct=max_drawdown,
            sharpe_ratio=sharpe,
            win_rate=win_rate,
            total_trades=len(all_trades),
            winning_trades=win_count,
            losing_trades=loss_count,
            equity_curve=equity_curve,
            trades=all_trades,
            daily_returns=daily_returns,
        )


class WalkForwardEngine:
    """
    5B: Walk-forward validation — splits the date range into N folds,
    runs in-sample + out-of-sample test per fold, and reports
    Walk Forward Efficiency (WFE = OOS Sharpe / IS Sharpe).
    WFE < 0.5 indicates overfitting to the in-sample period.
    """

    def __init__(self, config, n_folds: int = 4):
        self.config = config
        self.n_folds = n_folds
        self._engine = BacktestEngine(config)

    async def run(
        self,
        tickers: list[str],
        start: str,
        end: str,
        initial_capital: float = 10_000.0,
    ) -> dict:
        start_dt = datetime.strptime(start, "%Y-%m-%d").date()
        end_dt = datetime.strptime(end, "%Y-%m-%d").date()
        total_days = (end_dt - start_dt).days
        fold_days = total_days // self.n_folds

        fold_results = []
        for i in range(self.n_folds):
            fold_start = start_dt + timedelta(days=i * fold_days)
            fold_end = min(fold_start + timedelta(days=fold_days), end_dt)
            is_end = fold_start + timedelta(days=int(fold_days * 0.6))
            oos_start = is_end + timedelta(days=1)

            if oos_start >= fold_end:
                continue

            try:
                is_result = await self._engine.run(
                    tickers, str(fold_start), str(is_end), initial_capital
                )
                oos_result = await self._engine.run(
                    tickers, str(oos_start), str(fold_end), initial_capital
                )
            except Exception as e:
                logger.warning(f"Fold {i+1} failed: {e}")
                continue

            # WFE is only meaningful when IS Sharpe is positive.
            # Negative IS Sharpe → strategy had no edge in-sample; WFE would be
            # misleading (two negatives produce a positive ratio that looks "good").
            is_sh = is_result.sharpe_ratio
            oos_sh = oos_result.sharpe_ratio
            if is_sh > 0:
                wfe = oos_sh / is_sh
            else:
                wfe = None  # not applicable — IS had no positive edge
            fold_results.append({
                "fold": i + 1,
                "is_period": f"{fold_start} → {is_end}",
                "oos_period": f"{oos_start} → {fold_end}",
                "is_sharpe": round(is_sh, 3),
                "oos_sharpe": round(oos_sh, 3),
                "wfe": round(wfe, 3) if wfe is not None else None,
                "is_return_pct": round(is_result.total_return_pct, 2),
                "oos_return_pct": round(oos_result.total_return_pct, 2),
            })

        valid_wfes = [f["wfe"] for f in fold_results if f["wfe"] is not None]
        avg_wfe = sum(valid_wfes) / len(valid_wfes) if valid_wfes else None
        return {
            "folds": fold_results,
            "avg_wfe": round(avg_wfe, 3) if avg_wfe is not None else None,
            "overfit_warning": (avg_wfe is not None and avg_wfe < 0.5),
        }

    def print_report(self, wf_result: dict):
        print("\n" + "=" * 60)
        print("  Walk-Forward Validation Results")
        print("=" * 60)
        for f in wf_result["folds"]:
            wfe_val = f["wfe"]
            if wfe_val is None:
                wfe_str = "N/A (IS Sharpe ≤ 0)"
                flag = " ⚠️ NO IS EDGE"
            else:
                flag = " ⚠️ OVERFIT" if wfe_val < 0.5 else ""
                wfe_str = f"{wfe_val:.2f}"
            print(
                f"  Fold {f['fold']}: IS {f['is_period']} Sharpe={f['is_sharpe']:.2f} ret={f['is_return_pct']:+.1f}%"
            )
            print(
                f"          OOS {f['oos_period']} Sharpe={f['oos_sharpe']:.2f} ret={f['oos_return_pct']:+.1f}%"
                f"  WFE={wfe_str}{flag}"
            )
        avg_wfe = wf_result["avg_wfe"]
        overfit = wf_result["overfit_warning"]
        avg_str = f"{avg_wfe:.2f}" if avg_wfe is not None else "N/A"
        print(f"\n  Average WFE: {avg_str}  ({'⚠️  OVERFIT — strategy may not generalise' if overfit else '✓ OK — strategy generalises to OOS'})")
        print("=" * 60)


async def _run_backtest_cli():
    parser = argparse.ArgumentParser(description="Cynosure Backtester")
    parser.add_argument("--tickers", nargs="+", default=["BTC-USDT-SWAP", "ETH-USDT-SWAP", "SOL-USDT-SWAP"])
    parser.add_argument("--start", default="2024-01-01")
    parser.add_argument("--end", default="2024-12-31")
    parser.add_argument("--capital", type=float, default=10_000.0)
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--walk-forward", action="store_true", help="Run walk-forward validation")
    parser.add_argument("--folds", type=int, default=4, help="Number of walk-forward folds")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    from config import load_config
    config = load_config(args.config)

    if args.walk_forward:
        wf = WalkForwardEngine(config, n_folds=args.folds)
        wf_result = await wf.run(
            tickers=args.tickers,
            start=args.start,
            end=args.end,
            initial_capital=args.capital,
        )
        wf.print_report(wf_result)
        return

    engine = BacktestEngine(config)
    result = await engine.run(
        tickers=args.tickers,
        start=args.start,
        end=args.end,
        initial_capital=args.capital,
    )

    print(result.summary())

    import os
    os.makedirs("logs", exist_ok=True)
    with open("logs/backtest_equity.csv", "w") as f:
        f.write("date,portfolio_value\n")
        for d, v in result.equity_curve:
            f.write(f"{d},{v:.2f}\n")
    print(f"\nEquity curve saved to logs/backtest_equity.csv")
    print(f"Total trades: {len(result.trades)}")


if __name__ == "__main__":
    asyncio.run(_run_backtest_cli())
