"""
Cynosure Synthesis — LLM trading decision pipeline.

Includes:
  - run_synthesis:        single-pass LLM call → TradeProposal
  - run_ensemble_check:  secondary model sanity check
  - run_devils_advocate: challenge uncertain BUY proposals
  - Helper parsers/builders shared by the above
"""

import asyncio
import json
import logging
import re
from typing import Optional, Literal

import ollama
from pydantic import BaseModel, Field, ValidationError, field_validator
from rich.console import Console

import db
from utils import parse_json as _parse_json
from risk.rules import TradeProposal
from storage.memory import append_reasoning_log

logger = logging.getLogger("cynosure.agent")
console = Console()


# ---------------------------------------------------------------------------
# Pydantic model for structured LLM output
# ---------------------------------------------------------------------------

class _LLMDecision(BaseModel):
    """
    Structured output model for the trading synthesis LLM call.

    Flat schema only (no nested objects) — grammar-constrained decoding in
    small models (qwen3.5:4b) reliably fails on nested objects. Retry-with-
    error-feedback (native ollama loop) achieves >99% reliability vs ~85-90%
    with single-shot raw ollama.chat.
    """
    action:             Literal["BUY", "SELL", "SELL_ALL", "HOLD"]
    signals_aligned:    int   = Field(ge=0, le=10)
    timeframes_aligned: int   = Field(ge=0, le=3, default=0)
    reasoning:          str   = Field(min_length=10, max_length=500)
    notional:           float = Field(ge=0.0, default=0.0)

    @field_validator("reasoning", mode="before")
    @classmethod
    def strip_reasoning(cls, v):
        return str(v).strip()[:500] if v else "No reasoning provided."

    @field_validator("signals_aligned", "timeframes_aligned", mode="before")
    @classmethod
    def abs_int(cls, v):
        try:
            return abs(int(v))
        except (TypeError, ValueError):
            return 0


# Derive ollama format schema from Pydantic model to keep them in sync.
# Note: Ollama enforces `enum` and integer ranges at grammar level.
# Float `minimum`/`maximum` hints are added for prompt clarity but are NOT
# enforced at grammar level (llama.cpp GBNF limitation) — Pydantic validators
# do the actual clamping after decode.
def _build_decision_format() -> dict:
    schema = _LLMDecision.model_json_schema()
    schema.pop("title", None)
    for prop in schema.get("properties", {}).values():
        prop.pop("title", None)
    return schema

_DECISION_FORMAT = _build_decision_format()


# ---------------------------------------------------------------------------
# Helper: JSON repair and parsing
# ---------------------------------------------------------------------------

def _extract_json_objects(text: str) -> list[str]:
    """Extract all top-level JSON objects from text, handling nested braces."""
    results = []
    i = 0
    while i < len(text):
        if text[i] != '{':
            i += 1
            continue
        depth = 0
        in_string = False
        escape_next = False
        start = i
        end = -1
        for j in range(i, len(text)):
            c = text[j]
            if escape_next:
                escape_next = False
                continue
            if in_string:
                if c == '\\':
                    escape_next = True
                elif c == '"':
                    in_string = False
                continue
            if c == '"':
                in_string = True
            elif c == '{':
                depth += 1
            elif c == '}':
                depth -= 1
                if depth == 0:
                    end = j
                    break
        if end >= 0:
            results.append(text[start:end + 1])
            i = end + 1
        else:
            i += 1
    return results


def _build_proposal(ticker: str, data: dict) -> TradeProposal:
    action = data.get("action", "HOLD").upper()
    notional = data.get("notional")
    order_type = "market"  # always market; LLM field intentionally ignored for safety
    # SECURITY: always use the caller-supplied ticker, never trust the LLM's ticker field.
    # An LLM or prompt-injected response could substitute an arbitrary instrument
    # (e.g. "BTC-USDT-SWAP") causing orders to fire on the wrong market.
    return TradeProposal(
        ticker=ticker,
        action=action,
        order_type=order_type,
        confidence=0.0,  # Computed deterministically later
        reasoning=data.get("reasoning", ""),
        signals_aligned=int(data.get("signals_aligned", 0)),
        timeframes_aligned=int(data.get("timeframes_aligned", 0)),
        notional=float(notional) if notional else None,
        quantity=data.get("quantity"),
        limit_price=data.get("limit_price"),
    )


def _repair_json(text: str) -> str:
    """
    Attempt to repair common JSON malformations produced by small LLMs:
      - Truncated JSON (missing closing braces)
      - Trailing commas before } or ]
      - Python-style True/False/None
      - Unquoted string values for known string fields
    Returns the repaired string, or empty string if irreparable.
    """
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
    start = text.find("{")
    if start == -1:
        return ""
    text = text[start:]
    last = text.rfind("}")
    if last != -1:
        text = text[: last + 1]
    text = re.sub(r"\bTrue\b", "true", text)
    text = re.sub(r"\bFalse\b", "false", text)
    text = re.sub(r"\bNone\b", "null", text)
    text = re.sub(r",\s*([}\]])", r"\1", text)
    opens = text.count("{") - text.count("}")
    opens_bracket = text.count("[") - text.count("]")
    text = text + ("]" * max(opens_bracket, 0)) + ("}" * max(opens, 0))
    try:
        json.loads(text)
        return text
    except json.JSONDecodeError:
        return ""


def _parse_decision(ticker: str, text: str) -> Optional[TradeProposal]:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()

    # 1. Fast path: format=schema returns raw JSON
    try:
        return _build_proposal(ticker, json.loads(text))
    except (json.JSONDecodeError, ValueError, KeyError):
        pass

    # 2. Code-fence patterns
    for pattern in [r"```json\s*(\{.*?\})\s*```", r"```\s*(\{.*?\})\s*```"]:
        match = re.search(pattern, text, re.DOTALL)
        if match:
            try:
                return _build_proposal(ticker, json.loads(match.group(1)))
            except (json.JSONDecodeError, ValueError, KeyError):
                pass

    # 3. Balanced-brace extractor
    for candidate in _extract_json_objects(text):
        if '"action"' in candidate:
            try:
                return _build_proposal(ticker, json.loads(candidate))
            except (json.JSONDecodeError, ValueError, KeyError):
                pass

    # 4. Repair pass
    repaired = _repair_json(text)
    if repaired:
        try:
            return _build_proposal(ticker, json.loads(repaired))
        except (json.JSONDecodeError, ValueError, KeyError):
            pass

    # 5. Regex field extraction — last resort
    action_m = re.search(r'"action"\s*:\s*"(BUY|SELL|SELL_ALL|HOLD)"', text, re.IGNORECASE)
    sigs_m   = re.search(r'"signals_aligned"\s*:\s*([0-9]+)', text)
    reason_m = re.search(r'"reasoning"\s*:\s*"([^"]{10,})"', text)
    notional_m = re.search(r'"notional"\s*:\s*([0-9.]+)', text)
    if action_m:
        logger.debug(f"[{ticker}] Used regex field extraction as last-resort parser.")
        return _build_proposal(ticker, {
            "action":          action_m.group(1).upper(),
            "signals_aligned": int(sigs_m.group(1)) if sigs_m else 0,
            "reasoning":       reason_m.group(1) if reason_m else "Extracted via regex fallback.",
            "notional":        float(notional_m.group(1)) if notional_m else None,
        })

    logger.warning(f"[{ticker}] Could not extract decision. Defaulting to HOLD.")
    return TradeProposal(
        ticker=ticker,
        action="HOLD",
        order_type="market",
        confidence=0.0,
        reasoning="Failed to parse LLM decision output.",
        signals_aligned=0,
    )


def _log_decision(inst_id: str, proposal: "TradeProposal", mode: str = "") -> None:
    """Log the final trading decision with structured format, cyan-only."""
    action = proposal.action
    ticker_short = inst_id.replace("-USDT-SWAP", "")

    if action == "HOLD":
        logger.info(
            f"[dim]  HOLD  {ticker_short}[/dim]",
            extra={"markup": True},
        )
        return

    notional_str = f" [cyan]${proposal.notional:.2f}[/cyan]" if proposal.notional else ""
    mode_tag = f" [dim][{mode}][/dim]" if mode else ""

    logger.info(
        f"[cyan]{action:<8}[/cyan] {ticker_short}{notional_str}"
        f" | sig_str=[cyan]{proposal.confidence:.0%}[/cyan]"
        f" | tf=[cyan]{proposal.timeframes_aligned}[/cyan]/3"
        f"{mode_tag}",
        extra={"markup": True},
    )


# ---------------------------------------------------------------------------
# Main synthesis functions
# ---------------------------------------------------------------------------

async def run_synthesis(
    inst_id: str,
    brief: str,
    portfolio: dict,
    regime,
    past_context: str,
    lessons_text: str,
    config,
    constellation,
    system_prompt: str,
    memory=None,
    asset_class=None,
) -> Optional[TradeProposal]:
    """
    Single-pass LLM call: MarketBrief → JSON decision.

    Uses native ollama.chat (think=False) with Pydantic retry-with-error-feedback:
      - Attempt 1: grammar-constrained decoding via format=schema
      - On Pydantic validation failure: re-call with the exact error injected
        into the conversation so the model can self-correct (up to max_retries)
      - Final fallback: _parse_decision with JSON repair + regex extraction

    Uses native ollama client (not /v1/ OpenAI-compat) so think=False is
    honoured — prevents Qwen3's chain-of-thought from consuming all tokens
    before producing JSON (IncompleteOutputException with instructor).
    """
    from prompts.trading_system import _build_asset_context_block
    asset_block = _build_asset_context_block(asset_class) if asset_class is not None else ""
    regime_note = f"REGIME: {regime}\n" if regime else ""

    positions = portfolio.get("positions", {})
    if positions:
        pos_lines = []
        for sym, pos in positions.items():
            pnl = float(pos.get("unrealized_pnl_pct", 0) or 0)
            entry = float(pos.get("entry_price", 0) or 0)
            mark = float(pos.get("mark_price", 0) or 0)
            side = pos.get("side", "long")
            pnl_sign = "+" if pnl >= 0 else ""
            pos_lines.append(
                f"  {sym}: {side} | entry=${entry:.4g} mark=${mark:.4g} | P&L={pnl_sign}{pnl:.2f}%"
            )
        positions_str = "\n".join(pos_lines)
    else:
        positions_str = "  None"

    held_this_ticker = inst_id in positions
    position_status = (
        f"POSITION: HOLDING {inst_id} — you have OCO stop/TP protecting this position. "
        f"Default to HOLD. Only SELL_ALL if ≥2 timeframes reversed bearish AND P&L is outside -2% to +6% range."
        if held_this_ticker else
        f"POSITION: NOT HELD — output HOLD or BUY only. SELL/SELL_ALL are INVALID for {inst_id}."
    )

    unreal_usdt = portfolio.get("unrealized_pnl_usdt", 0.0)
    unreal_sign = "+" if unreal_usdt >= 0 else ""
    trade_count = memory.get_trade_count_today() if memory else 0
    user_content = (
        f"/nothink\n"
        f"{regime_note}"
        f"{asset_block}"
        f"{position_status}\n"
        f"Analyze {inst_id} and decide BUY / SELL / SELL_ALL / HOLD.\n\n"
        f"Portfolio:\n"
        f"  Value: ${portfolio.get('value', 0):.2f} | Cash: ${portfolio.get('cash', 0):.2f}\n"
        f"  Daily trades: {trade_count} | "
        f"Open positions P&L: {unreal_sign}${unreal_usdt:.2f}\n"
        f"  Open positions:\n{positions_str}\n\n"
        f"{brief}"
    )
    if past_context:
        user_content += f"\n\nSimilar past setups:\n{past_context[:350]}"
    if lessons_text:
        user_content += f"\n\nLearned lessons:\n{lessons_text[:250]}"
    user_content += "\n\nOutput your JSON decision now."

    ticker_short = inst_id.replace("-USDT-SWAP", "")
    logger.info(
        f"[dim][{inst_id}] synthesis → {config.llm.model} ({len(user_content)} ch)[/dim]",
        extra={"markup": True},
    )

    decision: Optional[_LLMDecision] = None
    output_text = ""
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user",   "content": user_content},
    ]
    ollama_opts = {
        "temperature": 0,
        "num_ctx":     config.llm.num_ctx,
        "num_predict": config.llm.num_predict,
    }

    max_retries = 3
    for attempt in range(1, max_retries + 1):
        try:
            spinner_label = (
                f"[dim cyan]thinking…[/dim cyan] [dim]{ticker_short}[/dim]"
                if attempt == 1 else
                f"[dim cyan]retry {attempt}/{max_retries}[/dim cyan] [dim]{ticker_short}[/dim]"
            )
            with console.status(spinner_label, spinner="dots"):
                response = await asyncio.to_thread(
                    ollama.chat,
                    model=config.llm.model,
                    messages=messages,
                    think=config.llm.think,
                    format=_DECISION_FORMAT,
                    options=ollama_opts,
                    keep_alive=-1,
                )
            output_text = response["message"].get("content", "")
            raw = _repair_json(output_text)
            data = json.loads(raw)
            decision = _LLMDecision(**data)
            break
        except (ValidationError, json.JSONDecodeError, KeyError) as e:
            err_msg = str(e)
            logger.warning(
                f"[{inst_id}] synthesis retry {attempt}/{max_retries} | {err_msg[:100]}"
            )
            if attempt < max_retries:
                messages = messages + [
                    {"role": "assistant", "content": output_text or "{}"},
                    {
                        "role": "user",
                        "content": (
                            f"Your previous response failed validation:\n{err_msg[:300]}\n\n"
                            "Fix the JSON and output ONLY the corrected JSON object "
                            "with keys: action, signals_aligned, "
                            "timeframes_aligned, reasoning, notional."
                        ),
                    },
                ]
        except Exception as e:
            logger.error(f"[{inst_id}] Synthesis attempt {attempt} unexpected error: {e}")
            if attempt == max_retries:
                return None

    if decision is not None:
        proposal = _build_proposal(inst_id, decision.model_dump())
    else:
        proposal = _parse_decision(inst_id, output_text)

        if memory is not None:
            append_reasoning_log(
                config.logging.reasoning_log,
                {"ticker": inst_id, "agent": "synthesis", "final": output_text},
            )

    return proposal


async def run_ensemble_check(
    inst_id: str,
    proposal: TradeProposal,
    config,
) -> TradeProposal:
    ensemble_model = config.llm.ensemble_model
    if not ensemble_model or proposal.action == "HOLD":
        return proposal

    check_prompt = (
        f"Quick sanity check for {inst_id} crypto swap trade proposal.\n"
        f"Action: {proposal.action} | Confidence: {proposal.confidence:.0%} | "
        f"Signals: {proposal.signals_aligned}\n"
        f"Reasoning: {proposal.reasoning[:300]}\n\n"
        f'Reply with JSON only: {{"agree": true, "concern": ""}}'
    )
    try:
        response = await asyncio.to_thread(
            ollama.chat,
            model=ensemble_model,
            messages=[
                {"role": "system", "content": "You are a fast crypto trading sanity checker. Reply with JSON only."},
                {"role": "user", "content": check_prompt},
            ],
            think=False,
            options={"temperature": 0.1, "num_ctx": config.llm.num_ctx, "num_predict": 80},
            keep_alive=-1,
        )
        text = response["message"].get("content", "")
        match = re.search(r"\{.*?\}", text, re.DOTALL)
        if match:
            data = json.loads(match.group(0))
            if not data.get("agree", True):
                concern = data.get("concern", "no reason given")
                logger.info(
                    f"[{inst_id}] ensemble disagree | {concern}"
                    f" | conf {proposal.confidence:.0%} → {max(0.0, proposal.confidence - 0.15):.0%}"
                )
                proposal.confidence = max(0.0, proposal.confidence - 0.15)
    except Exception as e:
        logger.debug(f"[{inst_id}] Ensemble check failed: {e}")

    return proposal


async def run_devils_advocate(
    inst_id: str,
    brief: str,
    proposal: TradeProposal,
    config,
) -> TradeProposal:
    """
    Challenge uncertain BUY proposals.
    Fires when da_confidence_min ≤ confidence ≤ da_confidence_max.
    Uses num_predict=200 only (no arbitrator round-trip).

    Outcomes:
      "ABORT"       → action set to HOLD
      "REDUCE_SIZE" → notional scaled by 0.6 (if already set)
      otherwise     → no change
    """
    from prompts.devils_advocate import build_debate_messages

    analyst_json = json.dumps({
        "action": proposal.action,
        "confidence": proposal.confidence,
        "signals_aligned": proposal.signals_aligned,
        "stop_loss_pct": proposal.stop_loss_pct,
        "take_profit_pct": proposal.take_profit_pct,
        "reasoning": proposal.reasoning,
    })
    devil_messages, _ = build_debate_messages(inst_id, brief[:1500], analyst_json)

    try:
        response = await asyncio.to_thread(
            ollama.chat,
            model=config.llm.model,
            messages=devil_messages,
            think=False,
            options={
                "temperature": 0.2,
                "num_ctx": config.llm.num_ctx,
                "num_predict": 200,
            },
            keep_alive=-1,
        )
        critique = response["message"].get("content", "")
        critique_upper = critique.upper()
        logger.info(
            f"[{inst_id}] DA critique | ...{critique[-120:].strip()}"
        )

        if "ABORT" in critique_upper:
            logger.warning(f"[{inst_id}] DA: ABORT → HOLD")
            proposal.action = "HOLD"
            proposal.reasoning += " [DA: ABORT]"
        elif "REDUCE_SIZE" in critique_upper:
            proposal.size_reduction_factor = 0.6
            logger.info(f"[{inst_id}] DA: REDUCE_SIZE | 0.6× factor queued (applied after Kelly sizing)")
            proposal.reasoning += " [DA: REDUCE_SIZE]"

    except Exception as e:
        logger.debug(f"[{inst_id}] Devil's Advocate failed (non-fatal): {e}")

    return proposal
