"""
Shared utilities used across Cynosure modules.
Import from here rather than defining locally in each file.
"""

import json
import os
from datetime import datetime, timezone


def parse_json(raw) -> dict:
    """
    Safely parse a tool result to dict.
    Handles: dict passthrough, empty strings, whitespace-only strings,
    invalid JSON, and None. Never raises.
    """
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return {}


def write_agent_state(status: str, **kwargs):
    """Write current agent status to memory/agent_state.json for Telegram /state command."""
    try:
        state = {
            "status": status,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        state.update({
            k: str(v) if not isinstance(v, (str, int, float, bool, type(None))) else v
            for k, v in kwargs.items()
        })
        os.makedirs("memory", exist_ok=True)
        with open("memory/agent_state.json", "w") as _f:
            json.dump(state, _f, default=str)
    except Exception:
        pass
