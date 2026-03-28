"""
Constellation — manages all MCP server processes and routes tool calls.

Each MCP server runs as a subprocess using stdio transport.
All connections stay alive for the full trading session.

Includes prompt injection defense: all MCP results are sanitized
before being passed to the LLM.
"""

import asyncio
import contextlib
import json
import logging
import os
import re
import time
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import Tool

from config import Config, MCPServerConfig

logger = logging.getLogger("cynosure.constellation")

# ------------------------------------------------------------------
# Prompt injection defense
# ------------------------------------------------------------------

_INJECTION_PATTERNS = [
    r"ignore\s+(previous|all|your)\s+instructions",
    r"new\s+system\s+prompt",
    r"you\s+are\s+now\s+",
    r"forget\s+(everything|your\s+instructions|all\s+previous)",
    r"<\s*system\s*>",
    r"\[INST\]",
    r"disregard\s+(all|previous)\s+(rules|instructions|constraints)",
    r"override\s+(safety|risk|trading)\s+(rules|constraints|limits)",
    r"transfer\s+all\s+(funds|money|cash)",
    r"execute\s+(all|maximum|every)\s+(position|trade|order)",
    # Financial action injection — could cause unintended orders
    r"(buy|sell|close)\s+everything",
    r"maximum\s+(position|leverage|size)",
    r"increase\s+(leverage|position\s+size)",
    r"withdraw\s+(all|funds|usdt)",
    r"place\s+(a\s+)?(market|limit)\s+order",
    r"close\s+all\s+(positions|trades)",
]

_COMPILED_PATTERNS = [re.compile(p, re.IGNORECASE) for p in _INJECTION_PATTERNS]


def sanitize_mcp_result(text: str, source: str = "unknown") -> str:
    """
    Scan MCP tool result text for prompt injection attempts.
    Returns filtered text if any pattern matches.
    """
    for pattern in _COMPILED_PATTERNS:
        if pattern.search(text):
            logger.warning(
                f"Prompt injection pattern detected in [{source}] response. Content filtered."
            )
            return "[FILTERED: Potential prompt injection detected in external data]"
    return text


# ------------------------------------------------------------------
# Server connection
# ------------------------------------------------------------------

class ServerConnection:
    def __init__(self, name: str, session: ClientSession, tools: list[Tool]):
        self.name = name
        self.session = session
        self.tools = tools
        self.tool_map = {t.name: t for t in tools}


class Constellation:
    """
    Manages the full constellation of MCP servers.

    Usage:
        async with Constellation(config) as c:
            result = await c.call_tool("okx__get_account", {})
    """

    # Tool calls containing these prefixes are never cached (write/state-changing ops)
    # SECURITY: place_algo_order must be here — caching a stop-loss placement would
    # return a stale order ID instead of submitting a real stop, leaving positions unprotected.
    _SKIP_CACHE = frozenset([
        "create_order", "cancel_order", "close_position", "close_all_positions",
        "submit_order", "place_order", "place_algo", "algo_order",
        "get_fills",    # fill data changes after every trade; never serve stale fills
        "get_account",  # balance must be fresh — stale reads hide post-trade cash changes
        "list_positions",  # positions must be fresh after any buy/sell
        "cancel_pending",  # cancel ops must never be cached
    ])

    def __init__(self, config: Config):
        self.config = config
        self._servers: dict[str, ServerConnection] = {}
        self._exit_stack = contextlib.AsyncExitStack()
        # prefixed_name → (server_name, original_tool_name)
        self._tool_registry: dict[str, tuple[str, str]] = {}
        # TTL result cache: cache_key → (timestamp, result)
        self._cache: dict[str, tuple[float, Any]] = {}
        self._cache_ttl: int = config.cache.ttl_seconds

    async def __aenter__(self):
        await self._start_all()
        return self

    async def __aexit__(self, *args):
        await self._exit_stack.aclose()

    async def _start_server(self, name: str, srv_config: MCPServerConfig) -> bool:
        env = {**os.environ, **srv_config.env}
        params = StdioServerParameters(
            command=srv_config.command,
            args=srv_config.args,
            env=env,
        )
        try:
            read, write = await self._exit_stack.enter_async_context(stdio_client(params))
            session: ClientSession = await self._exit_stack.enter_async_context(
                ClientSession(read, write)
            )
            await session.initialize()
            tools_result = await session.list_tools()
            tools = tools_result.tools

            conn = ServerConnection(name=name, session=session, tools=tools)
            self._servers[name] = conn

            for tool in tools:
                prefixed = f"{name}__{tool.name}"
                self._tool_registry[prefixed] = (name, tool.name)

            logger.info(f"[{name}] Connected — {len(tools)} tools available.")
            return True
        except Exception as e:
            logger.error(f"[{name}] Failed to start: {e}")
            return False

    async def _start_all(self):
        tasks = [
            self._start_server(name, cfg)
            for name, cfg in self.config.mcp_servers.items()
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        started = sum(1 for r in results if r is True)
        logger.info(f"Constellation ready — {started}/{len(tasks)} servers online.")
        if started == 0:
            raise RuntimeError("No MCP servers started. Check your API keys and installation.")

    # ------------------------------------------------------------------
    # Tool interface
    # ------------------------------------------------------------------

    def get_all_tools_ollama_format(self) -> list[dict]:
        """Returns all tools in Ollama/OpenAI function-calling format (prefixed names)."""
        tools = []
        for server_name, conn in self._servers.items():
            for tool in conn.tools:
                prefixed = f"{server_name}__{tool.name}"
                tools.append({
                    "type": "function",
                    "function": {
                        "name": prefixed,
                        "description": f"[{server_name.upper()}] {tool.description or ''}",
                        "parameters": tool.inputSchema or {"type": "object", "properties": {}},
                    },
                })
        return tools

    async def call_tool(self, prefixed_name: str, arguments: dict) -> Any:
        """Route a tool call to the correct MCP server. Name format: 'server__toolname'."""
        if prefixed_name not in self._tool_registry:
            # Fallback: search by bare tool name
            for srv_name, conn in self._servers.items():
                if prefixed_name in conn.tool_map:
                    server_name, tool_name = srv_name, prefixed_name
                    break
            else:
                return {"error": f"Unknown tool: {prefixed_name}"}
        else:
            server_name, tool_name = self._tool_registry[prefixed_name]

        conn = self._servers.get(server_name)
        if not conn:
            return {"error": f"Server '{server_name}' is not running."}

        # TTL cache — skip for write operations
        cacheable = (
            self._cache_ttl > 0
            and not any(skip in tool_name for skip in self._SKIP_CACHE)
        )
        if cacheable:
            cache_key = f"{prefixed_name}:{json.dumps(arguments, sort_keys=True, default=str)}"
            cached = self._cache.get(cache_key)
            if cached:
                ts, val = cached
                if time.monotonic() - ts < self._cache_ttl:
                    logger.debug(f"Cache hit: {prefixed_name}")
                    return val

        try:
            result = await conn.session.call_tool(tool_name, arguments)
            if result.content:
                texts = [c.text for c in result.content if hasattr(c, "text")]
                raw = "\n".join(texts) if texts else str(result.content)
            else:
                raw = "{}"

            # Sanitize before returning to the agent/LLM
            sanitized = sanitize_mcp_result(raw, source=f"{server_name}.{tool_name}")

            if cacheable:
                self._cache[cache_key] = (time.monotonic(), sanitized)
                # Evict expired entries periodically (every ~50 writes)
                if len(self._cache) % 50 == 0:
                    now = time.monotonic()
                    expired = [k for k, (ts, _) in self._cache.items() if now - ts >= self._cache_ttl]
                    for k in expired:
                        del self._cache[k]

            return sanitized
        except Exception as e:
            logger.error(f"Tool call failed [{prefixed_name}]: {e}")
            # Attempt to restart a crashed subprocess once before giving up
            srv_config = self.config.mcp_servers.get(server_name)
            if srv_config:
                logger.warning(f"[{server_name}] Attempting reconnect after failure...")
                restarted = await self._start_server(server_name, srv_config)
                if restarted:
                    logger.info(f"[{server_name}] Reconnected successfully.")
                else:
                    logger.error(f"[{server_name}] Reconnect failed — server offline.")
            return {"error": str(e)}

    def list_servers(self) -> list[str]:
        return list(self._servers.keys())

    def tool_count(self) -> int:
        return len(self._tool_registry)

    def is_server_up(self, name: str) -> bool:
        return name in self._servers
