"""
Halt flag — single source of truth for the trading halt file.

All modules that need to read/write the halt state import from here.
"""

import os
from datetime import datetime

HALT_FILE = "memory/halt.flag"


def is_halted() -> bool:
    return os.path.exists(HALT_FILE)


def set_halt(halted: bool):
    if halted:
        os.makedirs("memory", exist_ok=True)
        with open(HALT_FILE, "w") as f:
            f.write(str(datetime.now()))
    elif os.path.exists(HALT_FILE):
        os.remove(HALT_FILE)
