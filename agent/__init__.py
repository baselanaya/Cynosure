"""
Cynosure Agent package.

Backward-compatible re-export: `from agent import CynosureAgent` still works.
The class now lives in agent.agent; this file re-exports it.
"""
from agent.agent import CynosureAgent

__all__ = ["CynosureAgent"]
