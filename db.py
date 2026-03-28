"""
Cynosure — SQLite database layer.

Replaces the JSON file approach with a proper queryable store.
All writes are atomic. All reads return plain dicts/lists.

Tables:
  trades       — every executed order with full reasoning
  positions    — current open positions snapshot
  signals      — raw signal data per ticker per cycle (for calibration)
  performance  — daily portfolio snapshots for equity curve
  lessons      — LLM-generated lessons from reviewed trades
"""

import json
import logging
import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime
from typing import Any, Optional

logger = logging.getLogger("cynosure.db")

DB_PATH = "memory/cynosure.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp   TEXT NOT NULL,
    date        TEXT NOT NULL,
    ticker      TEXT NOT NULL,
    action      TEXT NOT NULL,
    notional    REAL,
    quantity    REAL,
    price       REAL,
    confidence  REAL,
    signals_aligned INTEGER,
    reasoning   TEXT,
    order_result TEXT,
    pnl_pct     REAL,           -- filled in at evening review
    outcome     TEXT            -- 'win' | 'loss' | 'open'
);

CREATE TABLE IF NOT EXISTS positions (
    ticker          TEXT PRIMARY KEY,
    qty             REAL,
    market_value    REAL,
    avg_entry_price REAL,
    unrealized_plpc REAL,
    updated_at      TEXT
);

CREATE TABLE IF NOT EXISTS signals (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp   TEXT NOT NULL,
    ticker      TEXT NOT NULL,
    source      TEXT NOT NULL,   -- okx | sentiment | funding | oi
    signal_type TEXT NOT NULL,   -- rsi | macd | momentum | fundamental | etc.
    value       TEXT,            -- JSON-encoded signal value
    direction   TEXT             -- bullish | bearish | neutral
);

CREATE TABLE IF NOT EXISTS performance (
    date            TEXT PRIMARY KEY,
    portfolio_value REAL,
    cash            REAL,
    daily_pnl_pct   REAL,
    trade_count     INTEGER,
    win_count       INTEGER,
    regime          TEXT
);

CREATE TABLE IF NOT EXISTS lessons (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  TEXT NOT NULL,
    ticker      TEXT,
    lesson      TEXT NOT NULL,
    source_trade_id INTEGER
);

CREATE TABLE IF NOT EXISTS position_meta (
    ticker          TEXT PRIMARY KEY,
    entry_price     REAL,
    tp_price        REAL,
    stop_pct        REAL,
    tp_pct          REAL,
    notional        REAL,
    trail_high      REAL,
    breakeven_done  INTEGER DEFAULT 0,
    opened_at       REAL,
    updated_at      TEXT
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


@contextmanager
def _connect(path: str = DB_PATH):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")  # safe concurrent reads
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(path: str = DB_PATH):
    """Create tables if they don't exist. Call once at startup."""
    with _connect(path) as conn:
        conn.executescript(SCHEMA)
    logger.info(f"Database initialised at {path}")


def clear_all(path: str = DB_PATH):
    """Wipe all data for a fresh start. Schema (tables) are preserved."""
    tables = ["trades", "positions", "signals", "performance", "lessons", "position_meta", "settings"]
    with _connect(path) as conn:
        for table in tables:
            conn.execute(f"DELETE FROM {table}")
    logger.info("Database cleared — all tables wiped, schema intact.")


# ------------------------------------------------------------------
# Trades
# ------------------------------------------------------------------

def record_trade(trade: dict, path: str = DB_PATH) -> int:
    """Insert a trade record. Returns the new row id."""
    today = str(date.today())
    with _connect(path) as conn:
        cur = conn.execute(
            """INSERT INTO trades
               (timestamp, date, ticker, action, notional, quantity, price,
                confidence, signals_aligned, reasoning, order_result, outcome)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                str(datetime.now()),
                today,
                trade.get("ticker"),
                trade.get("action"),
                trade.get("notional"),
                trade.get("quantity"),
                trade.get("price_at_decision"),
                trade.get("confidence"),
                trade.get("signals_aligned"),
                trade.get("reasoning"),
                json.dumps(trade.get("order_result", {})),
                "open",
            ),
        )
        return cur.lastrowid


def get_trades(date_str: Optional[str] = None, path: str = DB_PATH) -> list[dict]:
    """Get all trades, optionally filtered to a specific date."""
    with _connect(path) as conn:
        if date_str:
            rows = conn.execute(
                "SELECT * FROM trades WHERE date = ? ORDER BY timestamp DESC", (date_str,)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM trades ORDER BY timestamp DESC LIMIT 200"
            ).fetchall()
        return [dict(r) for r in rows]


def get_today_trades(path: str = DB_PATH) -> list[dict]:
    return get_trades(str(date.today()), path)


def update_trade_outcome(trade_id: int, pnl_pct: float, path: str = DB_PATH):
    # Use a small threshold: pnl_pct=0.0 means fill data was unavailable,
    # not a real breakeven trade. Require >0.01% to count as a win.
    outcome = "win" if pnl_pct > 0.01 else "loss"
    with _connect(path) as conn:
        conn.execute(
            "UPDATE trades SET pnl_pct = ?, outcome = ? WHERE id = ?",
            (pnl_pct, outcome, trade_id),
        )


# ------------------------------------------------------------------
# Positions
# ------------------------------------------------------------------

def upsert_positions(positions: dict, path: str = DB_PATH):
    """Replace the full positions snapshot."""
    now = str(datetime.now())
    with _connect(path) as conn:
        conn.execute("DELETE FROM positions")
        for ticker, pos in positions.items():
            conn.execute(
                """INSERT OR REPLACE INTO positions
                   (ticker, qty, market_value, avg_entry_price, unrealized_plpc, updated_at)
                   VALUES (?,?,?,?,?,?)""",
                (
                    ticker,
                    pos.get("qty") or pos.get("quantity"),
                    pos.get("market_value"),
                    pos.get("avg_entry_price"),
                    pos.get("unrealized_plpc"),
                    now,
                ),
            )


def get_positions(path: str = DB_PATH) -> list[dict]:
    with _connect(path) as conn:
        rows = conn.execute("SELECT * FROM positions").fetchall()
        return [dict(r) for r in rows]


# ------------------------------------------------------------------
# Position meta (trailing stop / breakeven state — survives restarts)
# ------------------------------------------------------------------

def save_position_meta(ticker: str, meta: dict, trail_high: float = 0.0, path: str = DB_PATH):
    """Persist trailing stop / breakeven metadata for a position."""
    with _connect(path) as conn:
        conn.execute(
            """INSERT OR REPLACE INTO position_meta
               (ticker, entry_price, tp_price, stop_pct, tp_pct, notional,
                trail_high, breakeven_done, opened_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                ticker,
                meta.get("entry_price", 0),
                meta.get("tp_price", 0),
                meta.get("stop_pct", 3.0),
                meta.get("tp_pct", 8.0),
                meta.get("notional", 0),
                trail_high,
                1 if meta.get("breakeven_done") else 0,
                meta.get("opened_at", 0),
                str(datetime.now()),
            ),
        )


def load_position_meta(path: str = DB_PATH) -> tuple[dict, dict]:
    """
    Load persisted position metadata on startup.
    Returns (position_meta_dict, trail_high_dict) keyed by ticker.
    """
    with _connect(path) as conn:
        rows = conn.execute("SELECT * FROM position_meta").fetchall()
    position_meta = {}
    trail_high = {}
    for r in rows:
        d = dict(r)
        ticker = d["ticker"]
        position_meta[ticker] = {
            "entry_price":    d["entry_price"],
            "tp_price":       d["tp_price"],
            "stop_pct":       d["stop_pct"],
            "tp_pct":         d["tp_pct"],
            "notional":       d["notional"],
            "breakeven_done": bool(d["breakeven_done"]),
            "opened_at":      d["opened_at"] or 0,
        }
        if d["trail_high"] and d["trail_high"] > 0:
            trail_high[ticker] = d["trail_high"]
    return position_meta, trail_high


def delete_position_meta(ticker: str, path: str = DB_PATH):
    """Remove metadata when a position is closed."""
    with _connect(path) as conn:
        conn.execute("DELETE FROM position_meta WHERE ticker = ?", (ticker,))


# ------------------------------------------------------------------
# Signals
# ------------------------------------------------------------------

def record_signal(
    ticker: str,
    source: str,
    signal_type: str,
    value,
    direction: str,
    path: str = DB_PATH,
):
    """Store one computed signal row (called every analysis cycle per ticker)."""
    with _connect(path) as conn:
        conn.execute(
            """INSERT INTO signals (timestamp, ticker, source, signal_type, value, direction)
               VALUES (?,?,?,?,?,?)""",
            (str(datetime.now()), ticker, source, signal_type, json.dumps(value), direction),
        )


def get_signal_history(
    ticker: str,
    signal_type: str,
    n: int = 5,
    path: str = DB_PATH,
) -> list[dict]:
    """Return the last N signal rows for a ticker+signal_type, newest first."""
    with _connect(path) as conn:
        rows = conn.execute(
            """SELECT timestamp, value, direction FROM signals
               WHERE ticker = ? AND signal_type = ?
               ORDER BY timestamp DESC LIMIT ?""",
            (ticker, signal_type, n),
        ).fetchall()
    return [dict(r) for r in rows]


def get_signal_trend_summary(ticker: str, path: str = DB_PATH) -> str:
    """
    Return a compact multi-line string showing the last 3 cycles for each
    tracked signal type. Example:
      rsi_1h: 65.2→61.8→58.1 (bearish)
      momentum_1h: +2.1%→+0.8%→-0.3% (bearish)
      timesfm_1h: bullish→neutral→bearish
    Returns empty string when no history exists yet.
    """
    signal_types = ["rsi_1h", "ema_1h", "ofi_1h", "direction_4h", "timesfm_4h"]
    lines = []
    with _connect(path) as conn:
        for stype in signal_types:
            rows = conn.execute(
                """SELECT value, direction FROM signals
                   WHERE ticker = ? AND signal_type = ?
                   ORDER BY timestamp DESC LIMIT 3""",
                (ticker, stype),
            ).fetchall()
            if not rows:
                continue
            # rows are newest-first; reverse for chronological left→right display
            rows = list(reversed(rows))
            values = []
            for r in rows:
                try:
                    v = json.loads(r["value"])
                    if isinstance(v, float):
                        values.append(f"{v:.1f}")
                    elif isinstance(v, dict):
                        # TimesFM returns a dict like {"direction": "bullish", "confidence": 0.7}
                        values.append(str(v.get("direction", r["direction"])))
                    else:
                        values.append(str(v))
                except Exception:
                    values.append(r["direction"])
            last_dir = rows[-1]["direction"] if rows else ""
            lines.append(f"  {stype}: {'→'.join(values)} ({last_dir})")
    return "\n".join(lines)


def get_direction_streak(ticker: str, n: int = 5, path: str = DB_PATH) -> int:
    """
    Count consecutive cycles the 4H direction signal has stayed the same.

    Uses direction_4h signal type (most reliable multi-TF aggregate).
    Queries the last N stored cycles, newest first, and counts how many
    leading entries share the same direction before a change occurs.

    Returns:
      +N = bullish for N consecutive cycles
      -N = bearish for N consecutive cycles
       0 = mixed, neutral, or insufficient data
    """
    with _connect(path) as conn:
        rows = conn.execute(
            """SELECT direction FROM signals
               WHERE ticker = ? AND signal_type = 'direction_4h'
               ORDER BY timestamp DESC LIMIT ?""",
            (ticker, n),
        ).fetchall()
    if not rows:
        return 0
    directions = [r["direction"] for r in rows]  # newest first
    current = directions[0]
    if current not in ("bullish", "bearish"):
        return 0
    # Count consecutive leading entries matching current direction
    streak = 0
    for d in directions:
        if d == current:
            streak += 1
        else:
            break
    return streak if current == "bullish" else -streak


# ------------------------------------------------------------------
# Performance
# ------------------------------------------------------------------

def record_daily_performance(
    portfolio_value: float,
    cash: float,
    daily_pnl_pct: float,
    regime: str = "unknown",
    path: str = DB_PATH,
):
    today = str(date.today())
    today_trades = get_today_trades(path)
    wins = sum(1 for t in today_trades if t.get("outcome") == "win")
    with _connect(path) as conn:
        conn.execute(
            """INSERT OR REPLACE INTO performance
               (date, portfolio_value, cash, daily_pnl_pct, trade_count, win_count, regime)
               VALUES (?,?,?,?,?,?,?)""",
            (today, portfolio_value, cash, daily_pnl_pct, len(today_trades), wins, regime),
        )


def get_performance_stats(days: int = 30, path: str = DB_PATH) -> dict:
    """Aggregate performance metrics for the last N calendar days."""
    with _connect(path) as conn:
        perf = conn.execute(
            "SELECT * FROM performance ORDER BY date DESC LIMIT ?", (days,)
        ).fetchall()
        trades = conn.execute(
            "SELECT * FROM trades WHERE date >= date('now', ? || ' days')",
            (f"-{int(days)}",),
        ).fetchall()

    if not perf:
        return {"trading_days": 0, "win_rate": 0.0, "max_drawdown": 0.0, "sharpe_ratio": 0.0}

    # perf is newest-first (ORDER BY date DESC); reverse to oldest-first for drawdown calc
    perf_chrono = list(reversed(perf))
    values = [r["portfolio_value"] for r in perf_chrono if r["portfolio_value"]]
    daily_pnls = [r["daily_pnl_pct"] for r in perf_chrono if r["daily_pnl_pct"] is not None]

    all_trades = [dict(t) for t in trades]
    closed = [t for t in all_trades if t.get("outcome") in ("win", "loss")]
    wins = [t for t in closed if t.get("outcome") == "win"]
    losses = [t for t in closed if t.get("outcome") == "loss"]
    win_rate = len(wins) / len(closed) if closed else 0.0

    avg_win_pct = (
        sum(abs(float(t.get("pnl_pct") or 0)) for t in wins) / len(wins)
        if wins else 8.0
    )
    avg_loss_pct = (
        sum(abs(float(t.get("pnl_pct") or 0)) for t in losses) / len(losses)
        if losses else 3.0
    )

    # Max drawdown from equity curve
    max_drawdown = 0.0
    if values:
        peak = values[0]
        for v in values:
            peak = max(peak, v)
            dd = (peak - v) / peak * 100 if peak > 0 else 0
            max_drawdown = max(max_drawdown, dd)

    # Simplified Sharpe: mean daily return / std dev * sqrt(365)
    # Crypto trades every day of the year; use 365, not the equity-market 252.
    sharpe = 0.0
    if len(daily_pnls) > 1:
        import statistics
        mean_r = statistics.mean(daily_pnls)
        std_r = statistics.stdev(daily_pnls)
        sharpe = (mean_r / std_r * (365 ** 0.5)) if std_r > 0 else 0.0

    return {
        "trading_days": len(perf),
        "win_rate": win_rate,
        "total_trades": len(all_trades),
        "closed_trades": len(closed),
        "max_drawdown": max_drawdown,
        "sharpe_ratio": sharpe,
        "avg_daily_pnl": sum(daily_pnls) / len(daily_pnls) if daily_pnls else 0.0,
        "avg_win_pct": avg_win_pct,
        "avg_loss_pct": avg_loss_pct,
    }


def get_weekly_summary(path: str = DB_PATH) -> dict:
    with _connect(path) as conn:
        perf = conn.execute(
            "SELECT * FROM performance WHERE date >= date('now', '-7 days') ORDER BY date DESC"
        ).fetchall()
        trades = conn.execute(
            "SELECT * FROM trades WHERE date >= date('now', '-7 days') ORDER BY timestamp DESC"
        ).fetchall()

    trade_list = [dict(t) for t in trades]
    closed = [t for t in trade_list if t.get("pnl_pct") is not None]
    wins = [t for t in closed if (t.get("pnl_pct") or 0) > 0]
    best = max(closed, key=lambda x: x.get("pnl_pct", 0), default=None)
    worst = min(closed, key=lambda x: x.get("pnl_pct", 0), default=None)

    weekly_pnl = sum(r["daily_pnl_pct"] or 0 for r in perf)

    return {
        "weekly_pnl_pct": weekly_pnl,
        "trade_count": len(trade_list),
        "win_count": len(wins),
        "win_rate": len(wins) / len(closed) if closed else 0.0,
        "best_trade": best,
        "worst_trade": worst,
        "trading_days": len(perf),
    }


# ------------------------------------------------------------------
# Lessons
# ------------------------------------------------------------------

def record_lesson(lesson: str, ticker: Optional[str] = None, source_trade_id: Optional[int] = None, path: str = DB_PATH):
    with _connect(path) as conn:
        conn.execute(
            "INSERT INTO lessons (created_at, ticker, lesson, source_trade_id) VALUES (?,?,?,?)",
            (str(datetime.now()), ticker, lesson, source_trade_id),
        )


def get_lessons(ticker: Optional[str] = None, n: int = 10, path: str = DB_PATH) -> list[str]:
    with _connect(path) as conn:
        if ticker:
            rows = conn.execute(
                "SELECT lesson FROM lessons WHERE ticker = ? ORDER BY created_at DESC LIMIT ?",
                (ticker, n),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT lesson FROM lessons ORDER BY created_at DESC LIMIT ?", (n,)
            ).fetchall()
        return [r["lesson"] for r in rows]


# get_trading_days_count() removed — never called anywhere


def get_open_trades(path: str = DB_PATH) -> list[dict]:
    """Get all trades that haven't been marked win/loss yet."""
    with _connect(path) as conn:
        rows = conn.execute(
            "SELECT * FROM trades WHERE outcome = 'open' ORDER BY timestamp DESC"
        ).fetchall()
        return [dict(r) for r in rows]


# count_day_trades() removed — PDT rule was removed in session 2, this function became dead code


def get_latest_performance(path: str = DB_PATH) -> dict:
    """Return the most recent daily performance snapshot (portfolio_value, cash, etc.)."""
    with _connect(path) as conn:
        row = conn.execute(
            "SELECT * FROM performance ORDER BY date DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row else {}


def get_recent_outcomes(n: int = 5, path: str = DB_PATH) -> list[str]:
    """Return the last N closed trade outcomes ('win' or 'loss'), newest first."""
    with _connect(path) as conn:
        rows = conn.execute(
            "SELECT outcome FROM trades WHERE outcome IN ('win', 'loss') ORDER BY timestamp DESC LIMIT ?",
            (n,),
        ).fetchall()
    return [r["outcome"] for r in rows]


def get_recent_trades_full(days: int = 7, path: str = DB_PATH) -> list[dict]:
    """Return full trade records for the last N days (for reflection agent)."""
    with _connect(path) as conn:
        rows = conn.execute(
            """SELECT ticker, action, pnl_pct, outcome, confidence, reasoning, timestamp
               FROM trades
               WHERE date >= date('now', ? || ' days')
               AND outcome IN ('win', 'loss')
               ORDER BY timestamp DESC LIMIT 50""",
            (f"-{int(days)}",),
        ).fetchall()
    return [dict(r) for r in rows]


def get_ticker_stats(ticker: str, days: int = 14, path: str = DB_PATH) -> dict:
    """Aggregate closed-trade P&L stats for a specific ticker over the last N days."""
    with _connect(path) as conn:
        rows = conn.execute(
            """SELECT pnl_pct, outcome FROM trades
               WHERE ticker = ? AND date >= date('now', ? || ' days')
               AND outcome IN ('win', 'loss')""",
            (ticker, f"-{int(days)}"),
        ).fetchall()
    closed = [dict(r) for r in rows]
    if not closed:
        return {"ticker": ticker, "closed_trades": 0, "cumulative_pnl_pct": 0.0, "win_rate": 0.0}
    wins = [t for t in closed if t["outcome"] == "win"]
    total_pnl = sum(float(t.get("pnl_pct") or 0) for t in closed)
    return {
        "ticker": ticker,
        "closed_trades": len(closed),
        "win_rate": len(wins) / len(closed),
        "cumulative_pnl_pct": total_pnl,
    }


def get_signal_outcome_pairs(
    signal_type: str, days: int = 14, path: str = DB_PATH
) -> list[tuple[float, float]]:
    """
    Join signals with closed trades on (ticker, same calendar date) to produce
    IC-computation pairs: (signal_direction_score, trade_pnl_pct).

    signal_direction_score: +1 = bullish, -1 = bearish, 0 = neutral
    """
    direction_sql = """
        CASE direction
            WHEN 'bullish' THEN 1.0
            WHEN 'bull'    THEN 1.0
            WHEN 'bearish' THEN -1.0
            WHEN 'bear'    THEN -1.0
            ELSE 0.0
        END
    """
    with _connect(path) as conn:
        rows = conn.execute(
            f"""
            SELECT {direction_sql} AS sig_score, t.pnl_pct
            FROM (
                -- One row per (ticker, date): the most recent signal of this type
                SELECT ticker, date(timestamp) AS sig_date, direction
                FROM signals s1
                WHERE signal_type = ?
                  AND timestamp >= datetime('now', ? || ' days')
                  AND timestamp = (
                      SELECT MAX(s2.timestamp)
                      FROM signals s2
                      WHERE s2.ticker = s1.ticker
                        AND s2.signal_type = s1.signal_type
                        AND date(s2.timestamp) = date(s1.timestamp)
                  )
            ) s
            JOIN trades t ON s.ticker = t.ticker
                AND s.sig_date = date(t.timestamp)
            WHERE t.outcome IN ('win', 'loss')
              AND t.pnl_pct IS NOT NULL
            """,
            (signal_type, f"-{int(days)}"),
        ).fetchall()
    return [(float(r[0]), float(r[1])) for r in rows]


def get_calibration_curve(path: str = DB_PATH) -> dict:
    """
    Bin all closed trades by confidence bucket (floor to 1 decimal place)
    and compute the observed win rate per bucket.
    Returns dict keyed by bucket string (e.g. "0.7") with trades/wins/win_rate.
    """
    with _connect(path) as conn:
        rows = conn.execute(
            """
            SELECT
                CAST(CAST(confidence * 10 AS INTEGER) AS REAL) / 10 AS bucket,
                COUNT(*) AS trades,
                SUM(CASE WHEN outcome = 'win' THEN 1 ELSE 0 END) AS wins
            FROM trades
            WHERE outcome IN ('win', 'loss') AND confidence IS NOT NULL
            GROUP BY CAST(confidence * 10 AS INTEGER)
            ORDER BY bucket
            """
        ).fetchall()
    result: dict = {}
    for r in rows:
        key = f"{float(r['bucket']):.1f}"
        trades = int(r["trades"])
        wins = int(r["wins"])
        result[key] = {
            "trades": trades,
            "wins": wins,
            "win_rate": wins / trades if trades > 0 else 0.0,
        }
    return result


def get_all_ticker_stats(days: int = 14, path: str = DB_PATH) -> dict[str, dict]:
    """Return per-ticker closed-trade stats for the last N days, keyed by ticker."""
    with _connect(path) as conn:
        rows = conn.execute(
            """SELECT ticker, pnl_pct, outcome FROM trades
               WHERE date >= date('now', ? || ' days') AND outcome IN ('win', 'loss')""",
            (f"-{int(days)}",),
        ).fetchall()
    by_ticker: dict[str, list] = {}
    for r in rows:
        by_ticker.setdefault(r["ticker"], []).append(dict(r))
    result = {}
    for ticker, trades in by_ticker.items():
        wins = [t for t in trades if t["outcome"] == "win"]
        total_pnl = sum(float(t.get("pnl_pct") or 0) for t in trades)
        result[ticker] = {
            "closed_trades": len(trades),
            "win_rate": len(wins) / len(trades),
            "cumulative_pnl_pct": total_pnl,
        }
    return result


def get_equity_history(days: int = 90, path: str = DB_PATH) -> list[dict]:
    """Return daily equity curve for the last N days (date + portfolio_value)."""
    with _connect(path) as conn:
        rows = conn.execute(
            "SELECT date, portfolio_value FROM performance ORDER BY date ASC LIMIT ?",
            (days,),
        ).fetchall()
    return [{"date": r["date"], "value": r["portfolio_value"]} for r in rows]


def get_yesterday_portfolio_value(path: str = DB_PATH) -> float:
    """Return yesterday's closing portfolio value as the daily P&L baseline."""
    with _connect(path) as conn:
        row = conn.execute(
            "SELECT portfolio_value FROM performance WHERE date < ? ORDER BY date DESC LIMIT 1",
            (str(date.today()),),
        ).fetchone()
    return float(row["portfolio_value"]) if row else 0.0


def get_day_start_value(path: str = DB_PATH) -> float:
    """Return the persisted start-of-day equity for today (0.0 if not yet set)."""
    key = f"day_start_{date.today()}"
    with _connect(path) as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return float(row["value"]) if row else 0.0


def set_day_start_value(value: float, path: str = DB_PATH):
    """Persist the start-of-day equity for today. Call once; restarts load this instead of resetting."""
    key = f"day_start_{date.today()}"
    with _connect(path) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
            (key, str(value)),
        )


def load_last_sold(path: str = DB_PATH) -> dict[str, float]:
    """Load persisted last-sold timestamps from DB. Returns {inst_id: unix_timestamp}."""
    with _connect(path) as conn:
        rows = conn.execute(
            "SELECT key, value FROM settings WHERE key LIKE 'last_sold_%'"
        ).fetchall()
    return {
        row["key"].removeprefix("last_sold_"): float(row["value"])
        for row in rows
    }


def save_last_sold(inst_id: str, ts: float, path: str = DB_PATH):
    """Persist a last-sold timestamp for re-entry cooldown survival across restarts."""
    key = f"last_sold_{inst_id}"
    with _connect(path) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
            (key, str(ts)),
        )
