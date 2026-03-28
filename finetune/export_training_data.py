"""
LoRA Fine-tuning Data Exporter

Exports closed trade history from SQLite as Alpaca-format instruction JSONL
suitable for fine-tuning Qwen3.5-9B (or any compatible LLM) on your own
trading decisions and their outcomes.

Usage:
    python finetune/export_training_data.py
    python finetune/export_training_data.py --out finetune/data/trades.jsonl --min-trades 50

Output format (Alpaca instruction fine-tuning):
    {
      "instruction": "You are an AI trading analyst. Given market context, output a trade decision.",
      "input": "<context with signals, regime, portfolio state>",
      "output": "<JSON decision + outcome label>"
    }

The model learns: "given these market conditions + signals → this decision → this outcome".
After enough examples (ideally 200+), the fine-tuned model should make better
BUY/SELL decisions for the specific tickers and regimes you actually trade.
"""

import argparse
import json
import os
import sys

# Add parent to path when run directly
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db


def export(output_path: str = "finetune/data/trades.jsonl", min_trades: int = 30):
    """Export closed trade records as instruction fine-tuning JSONL."""
    trades = db.get_trades()
    closed = [t for t in trades if t.get("outcome") in ("win", "loss")]

    if len(closed) < min_trades:
        print(
            f"Only {len(closed)} closed trades found (minimum {min_trades}). "
            f"Keep paper trading — fine-tune after accumulating more history."
        )
        return 0

    os.makedirs(os.path.dirname(output_path), exist_ok=True)

    instruction = (
        "You are Cynosure, an AI trading analyst using paper trading to learn. "
        "Given the market context below, output a trade decision in JSON format. "
        "Your goal is to maximize risk-adjusted returns while staying within risk limits."
    )

    exported = 0
    with open(output_path, "w") as f:
        for trade in closed:
            context = _build_input(trade)
            output = _build_output(trade)
            if not context or not output:
                continue

            record = {
                "instruction": instruction,
                "input": context,
                "output": output,
            }
            f.write(json.dumps(record) + "\n")
            exported += 1

    print(f"Exported {exported} training examples to {output_path}")
    print(f"Win rate in dataset: {_win_rate(closed):.1%}")
    print(f"\nNext step: run  python finetune/finetune.py --data {output_path}")
    return exported


def _build_input(trade: dict) -> str:
    """Build the 'input' field from a trade record."""
    lines = [
        f"Ticker: {trade.get('ticker', '?')}",
        f"Signals aligned: {trade.get('signals_aligned', '?')}",
        f"LLM confidence: {float(trade.get('confidence') or 0):.0%}",
        f"Trade date: {trade.get('date', '?')}",
    ]
    reasoning = trade.get("reasoning", "")
    if reasoning:
        lines.append(f"Analyst reasoning: {reasoning[:600]}")
    return "\n".join(lines)


def _build_output(trade: dict) -> str:
    """Build the 'output' field combining decision + observed outcome."""
    outcome = trade.get("outcome", "open")
    pnl = trade.get("pnl_pct")
    pnl_str = f"{pnl:+.2f}%" if pnl is not None else "unknown"

    decision = {
        "action": trade.get("action", "HOLD"),
        "notional": trade.get("notional"),
        "confidence": float(trade.get("confidence") or 0),
        "signals_aligned": trade.get("signals_aligned", 0),
        "reasoning": trade.get("reasoning", "")[:300],
    }

    outcome_label = {
        "win": f"CORRECT — trade closed with {pnl_str} gain",
        "loss": f"INCORRECT — trade closed with {pnl_str} loss",
    }.get(outcome, "OPEN — outcome not yet known")

    return json.dumps(decision, indent=2) + f"\n\n# Outcome: {outcome_label}"


def _win_rate(closed: list[dict]) -> float:
    if not closed:
        return 0.0
    wins = sum(1 for t in closed if t.get("outcome") == "win")
    return wins / len(closed)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Export trade history for LoRA fine-tuning")
    parser.add_argument("--out", default="finetune/data/trades.jsonl", help="Output JSONL path")
    parser.add_argument("--min-trades", type=int, default=30, help="Minimum closed trades required")
    args = parser.parse_args()

    db.init_db()
    export(args.out, args.min_trades)
