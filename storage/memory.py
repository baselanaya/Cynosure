"""
Memory layer — thin wrapper over db.py that keeps the same public interface
as the original JSON-based memory, now backed by SQLite.
"""

import json
import logging
import os
from datetime import date, datetime

import db

logger = logging.getLogger("cynosure.memory")


class Memory:
    """Persistent memory backed by SQLite via db.py."""

    def __init__(self):
        self._portfolio_cache: dict = {}
        self._daily_pnl: float = 0.0
        # Load the start-of-day baseline from yesterday's performance snapshot.
        # This ensures the daily loss limit isn't reset to zero after a crash/restart.
        self._session_start_value: float = self._load_start_of_day_value()

    def _load_start_of_day_value(self) -> float:
        """
        Load the daily P&L baseline in priority order:
          1. Today's persisted start value (written on first update_pnl of the day,
             survives restarts because it's in the DB).
          2. Yesterday's closing portfolio value (performance table, written by daily review).
          3. 0.0 — first ever run; update_pnl() will set the baseline from live equity.
        """
        try:
            today_start = db.get_day_start_value()
            if today_start > 0:
                logger.info(f"pnl baseline loaded from DB | ${today_start:.2f} (today's start)")
                return today_start
        except Exception:
            pass
        try:
            return db.get_yesterday_portfolio_value()
        except Exception:
            return 0.0

    # --- Portfolio state ---

    def update_portfolio(self, value: float, cash: float, positions: dict):
        self._portfolio_cache = {
            "value": value,
            "cash": cash,
            "positions": positions,
            "updated_at": str(datetime.now()),
        }
        db.upsert_positions(positions)

    def get_portfolio(self) -> dict:
        if self._portfolio_cache:
            return self._portfolio_cache
        # Reconstruct from DB
        positions_list = db.get_positions()
        positions = {p["ticker"]: p for p in positions_list}
        total_value = sum(float(p.get("market_value") or 0) for p in positions_list)
        return {"value": total_value, "cash": 0.0, "positions": positions}

    # --- Daily stats ---

    def record_trade(self, trade: dict) -> int:
        return db.record_trade(trade)

    def update_pnl(self, current_value: float):
        # First call with no DB baseline: lock in current equity as start-of-day
        # AND persist it so restarts don't reset the baseline mid-day.
        if self._session_start_value <= 0 and current_value > 0:
            self._session_start_value = current_value
            try:
                db.set_day_start_value(current_value)  # INSERT OR IGNORE — only writes once
            except Exception:
                pass
            logger.info(f"pnl baseline set | ${current_value:.2f} (first fetch, persisted)")
        start = self._session_start_value
        if start > 0:
            self._daily_pnl = ((current_value - start) / start) * 100

    def get_daily_pnl_pct(self) -> float:
        return self._daily_pnl

    def get_trade_count_today(self) -> int:
        return len(db.get_today_trades())

    def get_daily_summary(self) -> dict:
        trades = db.get_today_trades()
        return {
            "trades": trades,
            "pnl_pct": self._daily_pnl,
            "trade_count": len(trades),
        }

    def record_lesson(self, lesson: str, ticker: str | None = None, trade_id: int | None = None):
        db.record_lesson(lesson, ticker=ticker, source_trade_id=trade_id)

    def get_lessons(self, ticker: str | None = None, n: int = 5) -> list[str]:
        return db.get_lessons(ticker=ticker, n=n)


def append_reasoning_log(path: str, entry: dict):
    """Append a reasoning trace entry to the JSONL log (kept for reference/debugging)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    entry["timestamp"] = str(datetime.now())
    with open(path, "a") as f:
        f.write(json.dumps(entry, default=str) + "\n")


def append_trade_log(path: str, entry: dict):
    """Kept for legacy compatibility — primary storage is now SQLite."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    entry["timestamp"] = str(datetime.now())
    with open(path, "a") as f:
        f.write(json.dumps(entry, default=str) + "\n")
